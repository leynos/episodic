"""Operational maintenance commands for Episodic.

The package contains composition roots for short-lived operator jobs, such as
the generation-run recovery command. It deliberately sits outside the HTTP API
and worker runtimes so these jobs need only the database and maintenance
settings.
"""
