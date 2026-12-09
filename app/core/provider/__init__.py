"""
Provider adapter for AI agent backends.

This package isolates SDK-specific code behind a clean interface so that:
1. SDK version changes only affect the concrete adapter, not business logic
2. The codebase can be tested without spawning SDK subprocesses
"""
