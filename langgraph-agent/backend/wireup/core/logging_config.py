"""Structured logging configuration for WireUp."""

import logging
import sys

# Create logger
logger = logging.getLogger('wireup')
logger.setLevel(logging.INFO)

# Create console handler with formatting
handler = logging.StreamHandler(sys.stdout)
handler.setLevel(logging.INFO)

# Create formatter
formatter = logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
handler.setFormatter(formatter)

# Add handler to logger
logger.addHandler(handler)

# Prevent propagation to root logger
logger.propagate = False


def get_logger(name: str = 'wireup'):
    """Get a configured logger instance."""
    return logging.getLogger(name)
