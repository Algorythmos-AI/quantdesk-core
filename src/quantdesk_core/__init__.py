"""QuantDesk core: the shared safety library every QuantDesk service pins by hash.

Nothing here talks to a broker. It holds the checks that decide whether anything may: arming, the live flag, the
account allow and deny lists, kill files, the journal, the clock and calendar, and the contracts.
"""

__version__ = "0.2.0"
