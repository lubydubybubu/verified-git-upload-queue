"""Verified Git upload queue: explicit completion, frozen snapshots, verified delivery."""
from .engine import Network, Queue, Stop, main

__all__ = ['Queue', 'Stop', 'Network', 'main']
__version__ = '0.1.0'
