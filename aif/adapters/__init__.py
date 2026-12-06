"""Platform verification adapters for the planning framework."""
from .android import AndroidSnapshot, AndroidVerifier
from .base import CompositeVerifier, PostconditionVerifier, Verification
from .linux import LinuxSnapshot, LinuxVerifier

__all__ = [
    "AndroidSnapshot", "AndroidVerifier",
    "LinuxSnapshot", "LinuxVerifier",
    "CompositeVerifier", "PostconditionVerifier", "Verification",
]
