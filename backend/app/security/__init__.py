"""Security layer: untrusted-data handling, evidence integrity, tool/action gate, security decision log and the adversarial test lab.

The principle: an agent (and the model behind it) may be wrong or manipulated. Whatever it says, a critical action only happens if the
deterministic components in this package and in the Safety Agent allow it. Nothing here asks a model for permission.
"""
