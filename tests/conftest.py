"""Tests run against the base (desktop) settings whatever machine they're on: without this,
the RTX Spark laptop would auto-select its profile and change servers, LLM and GPU pool."""
import os

os.environ["QWENEMATICS_PROFILE"] = "desktop"
