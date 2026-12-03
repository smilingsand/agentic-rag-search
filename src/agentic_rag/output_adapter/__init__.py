"""Deterministic output boundaries; protocols are always selected by the caller."""
from .core import AdapterResult, OutputProtocol, adapt_output
from .presentation import PresentationContext, PresentationData, PresentationProtocol

__all__ = ['AdapterResult', 'OutputProtocol', 'adapt_output',
           'PresentationContext', 'PresentationData', 'PresentationProtocol']
