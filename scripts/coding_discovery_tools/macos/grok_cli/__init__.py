"""Grok CLI extraction for macOS.

Covers the CLI's native ``<grok home>`` config only. The Cursor files it also
reads, through ``[compat.cursor]``, are collected by the Cursor CLI extractors.
"""

from .mcp_config_extractor import MacOSGrokCliMCPConfigExtractor

__all__ = ['MacOSGrokCliMCPConfigExtractor']
