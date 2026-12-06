"""Advanced root-cause reasoning (Feature 9): temporal evidence, causal roles, evidence quality, recovery feedback.

Everything here is pure and system-agnostic: it reads the dependency graph and the evidence that was collected. It never sees a scenario's
ground truth, never calls a model, and never turns a model's confidence into a probability.
"""
