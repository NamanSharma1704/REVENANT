"""Source integrations. Each module fetches and parses one upstream API.

Integrations return plain models from ``gamebot.models`` and know nothing about
Discord or the database, so they can be tested and run on their own.
"""
