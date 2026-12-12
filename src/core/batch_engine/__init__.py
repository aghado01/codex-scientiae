"""Finite batches of domain-neutral jobs: plans, worker budgets, a greedy queue, and child supervision.

Modules import only the standard library and know nothing about what jobs do. Consumers plan
jobs and handle logistics; all concurrency lives here.
"""
