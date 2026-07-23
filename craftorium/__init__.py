"""Craftorium — per-user Telegram data warehouse.

Ingests all messages from registered Telegram groups into MongoDB, derives per-user
data (Dreamer's Questionnaire, AI-clustered topics), and projects an explicit graph
of dream-goals → topics → messages for progress tracking.
"""

__version__ = "0.1.0"
