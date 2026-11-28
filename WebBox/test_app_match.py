"""Offline regression test for get_app()'s relevance guard (_app_query_matches). Fully offline -- no network.

Added after get_app, searching real aptoide results for real queries, twice accepted a completely unrelated
app just because it happened to be the first structurally-valid APK returned: searching "PokeOne" matched
com.jumic.fivecraft6, and searching "Nexomon Extinction" matched com.TapInvasion ("Tap Invasion"). Neither
candidate's name/package has anything to do with the query -- get_app() had no check for that at all, only
"did it download and parse as an APK." This test locks in the fix using those exact real-world cases."""
import web_box as w

# --- the two real false matches that motivated this: both must now be rejected ---
assert not w._app_query_matches("PokeOne", "Five Craft 6", "com.jumic.fivecraft6")
assert not w._app_query_matches("Nexomon Extinction", "Tap Invasion", "com.TapInvasion")
# the same query against aptoide's *actual* listed name for that candidate (discovered on a live rerun after
# the first fix: a real one-word overlap -- "Extinction" -- that an "at least half the tokens" bar let
# through; short queries now need (almost) all their tokens to match, not just half)
assert not w._app_query_matches("Nexomon Extinction", "Tap To Extinction", "com.TapInvasion")

# --- a real match must still be accepted ---
assert w._app_query_matches("Nexomon Extinction", "Nexomon: Extinction", "com.vewointeractive.nexomon.extinction")
assert w._app_query_matches("evertales", "Evertales", "com.crescentmoongames.evertales")

# --- package-id queries require an exact (case-insensitive) package match, not token overlap ---
assert w._app_query_matches("com.vewointeractive.nexomon.extinction", "anything at all", "com.vewointeractive.nexomon.extinction")
assert w._app_query_matches("com.vewointeractive.nexomon.extinction", "x", "COM.VEWOINTERACTIVE.NEXOMON.EXTINCTION")
assert not w._app_query_matches("com.vewointeractive.nexomon.extinction", "Nexomon Extinction", "com.someoneelse.clone")

# --- partial-word overlap doesn't count as a hit (avoid "gold" matching "goldfish", etc.) ---
assert not w._app_query_matches("gold miner", "Goldfishbowl Simulator", "com.example.goldfishbowl")

# --- an uninformative query (all stopwords / too short) doesn't block anything ---
assert w._app_query_matches("the game", "Totally Unrelated Thing", "com.foo.bar")

print("ALL APP-MATCH TESTS PASSED")
