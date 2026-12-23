"""Independent local Process Broker for long-lived child process ownership across server restarts."""
from __future__ import annotations

from .client import ProcessBrokerClient
from .subscription import ProcessSubscription
from .protocol import (
    BROKER_LOCK_FILENAME,
    BROKER_LOG_FILENAME,
    BROKER_PROTOCOL_VERSION,
    BROKER_STATE_FILENAME,
    BrokerBufferGapError,
    BrokerCommitUncertainError,
    BrokerConflictError,
    BrokerEndpoint,
    BrokerError,
    BrokerProtocolMismatchError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
    BrokerUnavailableError,
    broker_state_path,
)
from .workspace import (
    get_workspace_process_broker,
    is_process_broker_enabled,
    peek_running_process_broker,
    shutdown_workspace_process_broker,
)

__all__ = [
    "BROKER_LOCK_FILENAME",
    "BROKER_LOG_FILENAME",
    "BROKER_PROTOCOL_VERSION",
    "BROKER_STATE_FILENAME",
    "BrokerBufferGapError",
    "BrokerCommitUncertainError",
    "BrokerConflictError",
    "BrokerEndpoint",
    "BrokerError",
    "BrokerProtocolMismatchError",
    "BrokerStaleWriterError",
    "BrokerStreamDisconnectedError",
    "BrokerUnavailableError",
    "broker_state_path",
    "ProcessBrokerClient",
    "ProcessSubscription",
    "get_workspace_process_broker",
    "is_process_broker_enabled",
    "peek_running_process_broker",
    "shutdown_workspace_process_broker",
]
