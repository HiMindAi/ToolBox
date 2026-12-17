// AppBox native container: one C++ core for desktop and Android.
//   - starts the Python backend (child process on desktop, embedded libpython on Android)
//   - serves the JavaScript frontend from <app>/frontend and proxies /api/* to the backend
//   - shows it in a native webview window (desktop, if built with -DAPPBOX_WEBVIEW) or the Android WebView (Java side)
// Build as an executable (default) or with -DAPPBOX_LIBRARY for the Android shared library.
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <map>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
#include <chrono>
#include <csignal>
#include <filesystem>
#include <mutex>

#ifdef _WIN32
  #include <winsock2.h>
  #include <ws2tcpip.h>
  #include <windows.h>
  typedef SOCKET sock_t;
  typedef int socklen_t;
  #define CLOSESOCK closesocket
#else
  #include <arpa/inet.h>
  #include <netinet/in.h>
  #include <sys/socket.h>
  #include <sys/wait.h>
  #include <unistd.h>
  typedef int sock_t;
  #define CLOSESOCK close
  #define INVALID_SOCKET (-1)
#endif
#ifdef APPBOX_EMBED_PYTHON
  #include <Python.h>
#endif
#ifdef __ANDROID__
  #include <android/log.h>
  #define ALOG(fmt, ...) __android_log_print(ANDROID_LOG_INFO, "AppBox", fmt, ##__VA_ARGS__)
#else
  #define ALOG(fmt, ...) ((void)0)
#endif

namespace {
struct Config { std::string dir, name = "app", frontend = "frontend", backend = "backend/main.py", python = "python3"; };
std::atomic<bool> g_stop{false};
Config g_cfg;
int g_backend_port = 0;
#ifdef _WIN32
PROCESS_INFORMATION g_proc{};
HANDLE g_job = nullptr;
#else
pid_t g_pid = -1;
#endif

std::string read_file(const std::string& p, bool* ok = nullptr) {
    std::ifstream f(p, std::ios::binary);
    if (ok) *ok = (bool)f;
    std::stringstream ss; ss << f.rdbuf(); return ss.str();
}
// Every backend writes its stdout/stderr to <app>/data/backend.log so failures can be diagnosed on any platform
// (a GUI process has no console; on Android python's stdout goes nowhere).
std::string backend_log_path() { return g_cfg.dir + "/data/backend.log"; }
void reset_backend_log() { std::error_code ec; std::filesystem::create_directories(g_cfg.dir + "/data", ec); std::filesystem::remove(backend_log_path(), ec); }
void report_backend_failure(const char* why) {
    std::string log = read_file(backend_log_path());
    if (log.size() > 4000) log = log.substr(log.size() - 4000);
    fprintf(stderr, "appbox: %s\n--- %s ---\n%s\n--- end of backend log ---\n", why, backend_log_path().c_str(), log.c_str());
    ALOG("%s\n%s", why, log.c_str());
}
// minimal "key": "value" extraction (app.json is written by AppBox, flat, string values)
std::string json_str(const std::string& j, const std::string& key, const std::string& def) {
    size_t k = j.find("\"" + key + "\""); if (k == std::string::npos) return def;
    size_t c = j.find(':', k), q1 = j.find('"', c); if (c == std::string::npos || q1 == std::string::npos) return def;
    std::string out; for (size_t i = q1 + 1; i < j.size() && j[i] != '"'; ++i) { if (j[i] == '\\' && i + 1 < j.size()) ++i; out += j[i]; }
    return out;
}
std::string join(const std::string& a, const std::string& b) { return (b.size() && (b[0] == '/' || (b.size() > 1 && b[1] == ':'))) ? b : a + "/" + b; }
bool is_pathlike(const std::string& s) { return s.find('/') != std::string::npos || s.find('\\') != std::string::npos; }

int free_port() {
    sock_t s = socket(AF_INET, SOCK_STREAM, 0); sockaddr_in a{}; a.sin_family = AF_INET; a.sin_addr.s_addr = htonl(INADDR_LOOPBACK); a.sin_port = 0;
    bind(s, (sockaddr*)&a, sizeof a); socklen_t l = sizeof a; getsockname(s, (sockaddr*)&a, &l); int p = ntohs(a.sin_port); CLOSESOCK(s); return p;
}
sock_t connect_local(int port) {
    sock_t s = socket(AF_INET, SOCK_STREAM, 0); sockaddr_in a{}; a.sin_family = AF_INET; a.sin_addr.s_addr = htonl(INADDR_LOOPBACK); a.sin_port = htons(port);
    if (connect(s, (sockaddr*)&a, sizeof a) != 0) { CLOSESOCK(s); return INVALID_SOCKET; }
    return s;
}
bool send_all(sock_t s, const char* d, size_t n) {
    while (n) { int k = (int)send(s, d, (int)n, 0); if (k <= 0) return false; d += k; n -= k; } return true;
}
const char* mime(const std::string& p) {
    static const std::map<std::string, const char*> m = {{"html","text/html; charset=utf-8"},{"js","text/javascript"},{"mjs","text/javascript"},{"css","text/css"},
        {"json","application/json"},{"png","image/png"},{"jpg","image/jpeg"},{"jpeg","image/jpeg"},{"gif","image/gif"},{"svg","image/svg+xml"},{"ico","image/x-icon"},
        {"wasm","application/wasm"},{"txt","text/plain; charset=utf-8"},{"woff","font/woff"},{"woff2","font/woff2"},{"map","application/json"}};
    size_t d = p.rfind('.'); if (d == std::string::npos) return "application/octet-stream";
    auto it = m.find(p.substr(d + 1)); return it == m.end() ? "application/octet-stream" : it->second;
}

void respond(sock_t c, int code, const char* status, const std::string& type, const std::string& body, bool head = false) {
    std::ostringstream h; h << "HTTP/1.1 " << code << " " << status << "\r\nContent-Type: " << type << "\r\nContent-Length: " << body.size()
                            << "\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
    std::string hs = h.str(); send_all(c, hs.data(), hs.size()); if (!head) send_all(c, body.data(), body.size());
}

void handle(sock_t c) {
    std::string req; char buf[8192]; size_t hend = std::string::npos;
    while (hend == std::string::npos && req.size() < (1 << 20)) {
        int n = (int)recv(c, buf, sizeof buf, 0); if (n <= 0) { CLOSESOCK(c); return; }
        req.append(buf, n); hend = req.find("\r\n\r\n");
    }
    if (hend == std::string::npos) { CLOSESOCK(c); return; }
    std::istringstream rl(req.substr(0, req.find("\r\n"))); std::string method, target, ver; rl >> method >> target >> ver;
    std::string path = target.substr(0, target.find('?'));
    // Content-Length (so the body can be relayed whole)
    size_t clen = 0; { std::string low = req.substr(0, hend); for (auto& ch : low) ch = (char)tolower(ch);
        size_t p = low.find("content-length:"); if (p != std::string::npos) clen = (size_t)atol(low.c_str() + p + 15); }
    while (req.size() < hend + 4 + clen && req.size() < (64u << 20)) { int n = (int)recv(c, buf, sizeof buf, 0); if (n <= 0) break; req.append(buf, n); }

    if (path.rfind("/api/", 0) == 0 || path == "/api") {                  // ---- proxy to the Python backend
        sock_t b = connect_local(g_backend_port);
        if (b == INVALID_SOCKET) { respond(c, 502, "Bad Gateway", "text/plain", "backend not reachable"); CLOSESOCK(c); return; }
        // force connection close so the response ends at EOF
        std::string r = req; size_t p = 0; std::string out; bool sawconn = false;
        std::istringstream is(r.substr(0, hend)); std::string line;
        while (std::getline(is, line)) { if (!line.empty() && line.back() == '\r') line.pop_back();
            std::string lo = line; for (auto& ch : lo) ch = (char)tolower(ch);
            if (lo.rfind("connection:", 0) == 0) { out += "Connection: close\r\n"; sawconn = true; } else if (lo.rfind("accept-encoding:", 0) == 0) {} else out += line + "\r\n"; }
        (void)p; if (!sawconn) out += "Connection: close\r\n"; out += "\r\n"; out += r.substr(hend + 4);
        send_all(b, out.data(), out.size());
        for (;;) { int n = (int)recv(b, buf, sizeof buf, 0); if (n <= 0) break; if (!send_all(c, buf, n)) break; }
        CLOSESOCK(b); CLOSESOCK(c); return;
    }
    if (method != "GET" && method != "HEAD") { respond(c, 405, "Method Not Allowed", "text/plain", "only GET/HEAD for static files"); CLOSESOCK(c); return; }
    // ---- static frontend
    std::string rel; for (size_t i = 0; i < path.size(); ++i) {                // percent-decode
        if (path[i] == '%' && i + 2 < path.size()) { rel += (char)strtol(path.substr(i + 1, 2).c_str(), nullptr, 16); i += 2; } else rel += path[i]; }
    if (rel.find("..") != std::string::npos || rel.find('\\') != std::string::npos) { respond(c, 400, "Bad Request", "text/plain", "bad path"); CLOSESOCK(c); return; }
    if (rel == "/" || rel.empty()) rel = "/index.html";
    std::string root = join(g_cfg.dir, g_cfg.frontend); bool ok = false;
    std::string body = read_file(root + rel, &ok);
    if (!ok || rel.back() == '/') { body = read_file(root + "/index.html", &ok); rel = "/index.html"; }   // SPA fallback
    if (!ok) respond(c, 404, "Not Found", "text/plain", "frontend/index.html missing", method == "HEAD");
    else respond(c, 200, "OK", mime(rel), body, method == "HEAD");
    CLOSESOCK(c);
}

int serve(int port) {
    sock_t s = socket(AF_INET, SOCK_STREAM, 0); int one = 1; setsockopt(s, SOL_SOCKET, SO_REUSEADDR, (const char*)&one, sizeof one);
    sockaddr_in a{}; a.sin_family = AF_INET; a.sin_addr.s_addr = htonl(INADDR_LOOPBACK); a.sin_port = htons(port);   // loopback only
    if (bind(s, (sockaddr*)&a, sizeof a) != 0 || listen(s, 64) != 0) return -1;
    socklen_t l = sizeof a; getsockname(s, (sockaddr*)&a, &l); int actual = ntohs(a.sin_port);
    std::thread([s] { while (!g_stop) { sock_t c = accept(s, nullptr, nullptr); if (c == INVALID_SOCKET) continue; std::thread(handle, c).detach(); } }).detach();
    return actual;
}

bool backend_alive() {                      // false once the Python process has exited (so a crashing backend fails fast)
#ifdef _WIN32
    DWORD code = 0; return !g_proc.hProcess || (GetExitCodeProcess(g_proc.hProcess, &code) && code == STILL_ACTIVE);
#elif !defined(APPBOX_EMBED_PYTHON)
    int st; return g_pid <= 0 || waitpid(g_pid, &st, WNOHANG) == 0;
#else
    return true;
#endif
}

bool wait_port(int port, int secs) {
    for (int i = 0; i < secs * 20; ++i) { sock_t s = connect_local(port); if (s != INVALID_SOCKET) { CLOSESOCK(s); return true; }
        if (g_stop || !backend_alive()) return false;
        std::this_thread::sleep_for(std::chrono::milliseconds(50)); }
    return false;
}

bool start_backend() {
    g_backend_port = free_port();
    reset_backend_log();                 // backend.log holds the current run only
    std::string script = join(g_cfg.dir, g_cfg.backend), data = join(g_cfg.dir, "data");
    std::string port = std::to_string(g_backend_port);
#ifdef APPBOX_EMBED_PYTHON                      // Android: no python binary, run the backend inside libpython
    setenv("APPBOX_PORT", port.c_str(), 1); setenv("APPBOX_DATA_DIR", data.c_str(), 1); setenv("PYTHONPATH", join(g_cfg.dir, "pylib").c_str(), 1);
    setenv("PYTHONHOME", join(g_cfg.dir, "pyhome").c_str(), 1);
    std::filesystem::create_directories(data);
    std::string logp = backend_log_path();
    std::thread([script, logp] {
        Py_Initialize();
        std::string redirect = "import sys\nsys.stdout = sys.stderr = open(r'" + logp + "', 'a', buffering=1)\n";
        PyRun_SimpleString(redirect.c_str());
        FILE* f = fopen(script.c_str(), "r");
        if (f) PyRun_SimpleFile(f, script.c_str()); else { ALOG("backend script missing: %s", script.c_str()); }
    }).detach();
    bool up = wait_port(g_backend_port, 30);
    if (!up) report_backend_failure("backend did not open its port");
    return up;
#elif defined(_WIN32)
    SetEnvironmentVariableA("APPBOX_PORT", port.c_str()); SetEnvironmentVariableA("APPBOX_DATA_DIR", data.c_str()); SetEnvironmentVariableA("PYTHONPATH", join(g_cfg.dir, "pylib").c_str());
    std::string py = is_pathlike(g_cfg.python) ? join(g_cfg.dir, g_cfg.python) : g_cfg.python;
    std::string cmd = "\"" + py + "\" \"" + script + "\""; STARTUPINFOA si{}; si.cb = sizeof si;
    std::filesystem::create_directories(data);
    SECURITY_ATTRIBUTES sa{sizeof sa, nullptr, TRUE};
    HANDLE logh = CreateFileA(backend_log_path().c_str(), FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (logh != INVALID_HANDLE_VALUE) { si.dwFlags = STARTF_USESTDHANDLES; si.hStdOutput = si.hStdError = logh; si.hStdInput = GetStdHandle(STD_INPUT_HANDLE); }
    SetEnvironmentVariableA("PYTHONUNBUFFERED", "1");
    g_job = CreateJobObjectA(nullptr, nullptr);
    if (g_job) { JOBOBJECT_EXTENDED_LIMIT_INFORMATION li{}; li.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        SetInformationJobObject(g_job, JobObjectExtendedLimitInformation, &li, sizeof li); }
    if (!CreateProcessA(nullptr, &cmd[0], nullptr, nullptr, TRUE, CREATE_NO_WINDOW | CREATE_SUSPENDED, nullptr, g_cfg.dir.c_str(), &si, &g_proc)) {
        fprintf(stderr, "appbox: cannot start Python '%s' (error %lu). The app folder must contain python/python.exe (AppBox bundles it) or app.json \"python\" must name an installed Python.\n", py.c_str(), GetLastError());
        return false; }
    if (g_job) AssignProcessToJobObject(g_job, g_proc.hProcess);
    ResumeThread(g_proc.hThread);
    bool up = wait_port(g_backend_port, 30);
    if (!up) report_backend_failure("backend did not start (exited, or no port within 30 s)");
    return up;
#else
    std::string py = is_pathlike(g_cfg.python) ? join(g_cfg.dir, g_cfg.python) : g_cfg.python;
    g_pid = fork();
    if (g_pid == 0) {
        setenv("APPBOX_PORT", port.c_str(), 1); setenv("APPBOX_DATA_DIR", data.c_str(), 1); setenv("PYTHONUNBUFFERED", "1", 1); setenv("PYTHONPATH", join(g_cfg.dir, "pylib").c_str(), 1);
        std::filesystem::create_directories(data);
        { FILE* lf = fopen(backend_log_path().c_str(), "a"); if (lf) { dup2(fileno(lf), 1); dup2(fileno(lf), 2); } }
        if (chdir(g_cfg.dir.c_str()) != 0) _exit(126);
        execlp(py.c_str(), py.c_str(), script.c_str(), (char*)nullptr); _exit(127);
    }
    bool up = g_pid > 0 && wait_port(g_backend_port, 30);
    if (!up) report_backend_failure("backend did not start (exited, or no port within 30 s)");
    return up;
#endif
}

void stop_backend() {
#ifdef _WIN32
    if (g_proc.hProcess) TerminateProcess(g_proc.hProcess, 0);
#elif !defined(APPBOX_EMBED_PYTHON)
    if (g_pid > 0) { kill(g_pid, SIGTERM); int st; for (int i = 0; i < 20 && waitpid(g_pid, &st, WNOHANG) == 0; ++i) std::this_thread::sleep_for(std::chrono::milliseconds(50)); kill(g_pid, SIGKILL); waitpid(g_pid, &st, 0); }
#endif
}

void load_config(const std::string& dir) {
    { std::error_code ec; auto ab = std::filesystem::absolute(dir, ec); g_cfg.dir = ec ? dir : ab.lexically_normal().string(); }
    while (g_cfg.dir.size() > 1 && (g_cfg.dir.back() == '/' || g_cfg.dir.back() == '\\')) g_cfg.dir.pop_back();
    std::string j = read_file(g_cfg.dir + "/app.json");
    g_cfg.name = json_str(j, "name", "app"); g_cfg.frontend = json_str(j, "frontend", "frontend");
    g_cfg.backend = json_str(j, "backend", "backend/main.py"); g_cfg.python = json_str(j, "python", "python3");
}
}  // namespace

// ---- library entry points (Android JNI glue and tests call these) ----
extern "C" int appbox_start(const char* app_dir, int ui_port) {
#ifdef APPBOX_EMBED_PYTHON
    // Android may call this again (activity recreated). CPython lives in this process and cannot be started twice
    // (a second Py_Initialize + PyRun from another thread without the GIL crashes), so the first call wins.
    static std::mutex start_mutex; static int running_port = 0;
    std::lock_guard<std::mutex> start_lock(start_mutex);
    if (running_port > 0) { ALOG("appbox_start: already running on port %d", running_port); return running_port; }
#endif
#ifdef _WIN32
    WSADATA w; WSAStartup(MAKEWORD(2, 2), &w);
#endif
#ifdef SIGPIPE
    signal(SIGPIPE, SIG_IGN);
#endif
    load_config(app_dir);
    if (!start_backend()) { fprintf(stderr, "appbox: backend failed to start\n"); return -1; }
    int p = serve(ui_port);
    ALOG("APPBOX_READY http://127.0.0.1:%d/", p);
#ifdef APPBOX_EMBED_PYTHON
    running_port = p;
#endif
    return p;
}
extern "C" void appbox_stop() {
#ifdef APPBOX_EMBED_PYTHON
    return;                         // Android: backend + server live exactly as long as the process; never tear down half of it
#endif
    g_stop = true; stop_backend(); }

#ifndef APPBOX_LIBRARY
#ifdef APPBOX_WEBVIEW
  #include "webview.h"
#endif
static void on_signal(int) { g_stop = true; }
// A double-clicked app gets no --app-dir: use the "app" folder next to the executable, wherever it was started from.
static std::string default_app_dir() {
    std::error_code ec;
#ifdef _WIN32
    char buf[MAX_PATH] = {0}; GetModuleFileNameA(nullptr, buf, MAX_PATH); std::filesystem::path exe(buf);
#else
    std::filesystem::path exe = std::filesystem::read_symlink("/proc/self/exe", ec);
#endif
    auto app = exe.parent_path() / "app";
    return std::filesystem::exists(app / "app.json", ec) ? app.string() : std::string(".");
}
int main(int argc, char** argv) {
    std::string dir = default_app_dir(); bool headless = false; int port = 0;
    for (int i = 1; i < argc; ++i) { std::string a = argv[i];
        if (a == "--app-dir" && i + 1 < argc) dir = argv[++i]; else if (a == "--headless") headless = true; else if (a == "--port" && i + 1 < argc) port = atoi(argv[++i]); }
    signal(SIGINT, on_signal); signal(SIGTERM, on_signal);
    int p = appbox_start(dir.c_str(), port); if (p < 0) { appbox_stop(); return 1; }
    std::string url = "http://127.0.0.1:" + std::to_string(p) + "/";
    printf("APPBOX_READY %s\n", url.c_str()); fflush(stdout);
#ifdef APPBOX_WEBVIEW
    if (!headless) { webview::webview w(false, nullptr); w.set_title(g_cfg.name); w.set_size(1100, 760, WEBVIEW_HINT_NONE); w.navigate(url); w.run(); appbox_stop(); return 0; }
#endif
    (void)headless;
    while (!g_stop) std::this_thread::sleep_for(std::chrono::milliseconds(100));
    appbox_stop(); return 0;
}
#endif
