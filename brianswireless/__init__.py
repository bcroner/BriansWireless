"""BriansWireless: software to run a wireless carrier."""
from .billing import Billing
from .metering import Metering
from .service import Service
from .store import CarrierError, InsufficientFunds, Store, load_config, load_master_key, money

__version__ = "1.0.0"


class Carrier(Service, Billing, Metering, Store):
    """Everything a carrier does, over one SQLite database."""
