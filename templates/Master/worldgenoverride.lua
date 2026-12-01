-- Forest: normal world generation with the "Relaxed" play style (chosen in-game):
-- hunger, cold/heat and darkness can't kill you, less damage taken, no max-health penalty,
-- respawn at the Florid Postern, the world never resets, fewer hounds/shadow creatures,
-- no wildfires. Caves follow these because they are master-controlled settings.
return {
  override_enabled = true,
  worldgen_preset = "RELAXED",
  settings_preset = "RELAXED",
  overrides = {},
}
