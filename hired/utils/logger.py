import logging

def get_logger(name: str = __name__) -> logging.Logger:
    """Create a module-level logger with a consistent format.

    Args:
        name: Logger name, usually ``__name__``.
    Returns:
        Configured ``logging.Logger`` instance.
    """
    logger = logging.getLogger(name)
    # Leave handler configuration to the application to avoid leaking data from
    # library use into unsolicited stderr or application logs.
    return logger
