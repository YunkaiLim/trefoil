"""The arena: small games that show how each lane reasons and writes code from a spec.

Main mode: every lane reads a game's rules once and writes a bot under a size cap; the bots
then play each other and two baseline bots with no model in the loop. Live play, where a lane
is asked for every decision, is kept for a few matches as a comparison. docs/ARENA.md has
the whole design; nothing here steers routing, seats or scores."""
