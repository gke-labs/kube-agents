#!/usr/bin/env python3
"""Azure DevOps Repos (Services at dev.azure.com and self-hosted Server).

Everything that only Azure DevOps knows is in this directory. The registry
imports the class and nothing else here; see `../registry.py`.
"""

from .forge import AzureDevOpsForge

__all__ = ["AzureDevOpsForge"]
