import os
import sys
import yaml
from logger import logger
from datetime import datetime
import time
import argparse
import warnings
from orders import OrderTracker
from brokers.dhan import DhanBroker
from dhanhq import MarketFeed
import logging

warnings.filterwarnings("ignore")
logger.setLevel(logging.INFO)

class SurvivorStrategy:
    """
    Survivor Options Trading Strategy - Adapted for Dhan HQ
    """

    def __init__(self, broker, config, order_manager):
        for k, v in config.items():
            setattr(self, f'strat_var_{k}', v)

        self.broker = broker
        self.order_manager = order_manager

        self.broker.download_instruments(self.strat_var_fno_exchange_segment)

        expiry_date = datetime.strptime(self.strat_var_expiry_date, '%Y-%m-%d')
        self.instruments = self.broker.instruments_df[
            (self.broker.instruments_df['expiry'].dt.date == expiry_date.date()) &
            (self.broker.instruments_df['name'] == 'NIFTY')
        ].copy()

        if self.instruments.shape[0] == 0:
            logger.error(f"No instruments found for NIFTY with expiry {self.strat_var_expiry_date}")
            sys.exit(1)

        self.strike_difference = None
        self._initialize_state()

        self.strike_difference = self._get_strike_difference()
        logger.info(f"Strike difference for the series is {self.strike_difference}")

    def _nifty_quote(self):
        return self.broker.get_quote(
            security_ids=[self.strat_var_index_security_id],
            exchange_segment=self.strat_var_index_exchange_segment
        )

    def _initialize_state(self):
        self.pe_reset_gap_flag = 0
        self.ce_reset_gap_flag = 0

        current_quote = self._nifty_quote()
        if not current_quote or self.strat_var_index_security_id not in current_quote:
            logger.error("Could not fetch initial NIFTY quote. Exiting.")
            sys.exit(1)

        initial_price = current_quote[self.strat_var_index_security_id]['last_price']

        self.nifty_pe_last_value = self.strat_var_pe_start_point if self.strat_var_pe_start_point != 0 else initial_price
        self.nifty_ce_last_value = self.strat_var_ce_start_point if self.strat_var_ce_start_point != 0 else initial_price

        logger.info(f"Nifty PE Start Value: {self.nifty_pe_last_value}, Nifty CE Start Value: {self.nifty_ce_last_value}")

    def _get_strike_difference(self):
        if self.strike_difference is not None:
            return self.strike_difference

        ce_instruments = self.instruments[self.instruments['instrument_type'] == 'CE'].sort_values('strike')
        if ce_instruments.shape[0] < 2:
            logger.error("Not enough CE instruments to calculate strike difference.")
            return 50

        self.strike_difference = abs(ce_instruments['strike'].diff().mode()[0])
        return self.strike_difference

    def on_ticks_update(self, ticks):
        if str(ticks.get('security_id')) != str(self.strat_var_index_security_id):
            return

        current_price = ticks.get('ltp')
        if current_price is None:
            return

        self._handle_pe_trade(current_price)
        self._handle_ce_trade(current_price)
        self._reset_reference_values(current_price)
        self._log_stable_market(current_price)

    def _check_sell_multiplier_breach(self, sell_multiplier):
        if sell_multiplier > self.strat_var_sell_multiplier_threshold:
            logger.warning(f"Sell multiplier {sell_multiplier} breached threshold {self.strat_var_sell_multiplier_threshold}")
            return True
        return False

    def _place_and_track_order(self, instrument, quantity, price):
        """Places an order and adds it to the order tracker."""
        order_id = self.broker.place_order(
            security_id=instrument['instrument_token'],
            exchange_segment=self.strat_var_fno_exchange_segment,
            transaction_type=self.strat_var_trans_type,
            quantity=quantity,
            order_type=self.strat_var_order_type,
            product_type=self.strat_var_product_type
        )

        if order_id:
            logger.info(f"Successfully placed order for {instrument['tradingsymbol']}, Order ID: {order_id}")
            order_details = {
                "order_id": order_id, "symbol": instrument['tradingsymbol'],
                "transaction_type": self.strat_var_trans_type, "quantity": quantity,
                "price": price, "timestamp": datetime.now().isoformat(),
            }
            self.order_manager.add_order(order_details)
            return True
        return False

    def _trade_handler(self, current_price, option_type):
        is_pe = option_type == "PE"
        last_value = self.nifty_pe_last_value if is_pe else self.nifty_ce_last_value
        gap = self.strat_var_pe_gap if is_pe else self.strat_var_ce_gap
        price_diff = current_price - last_value if is_pe else last_value - current_price

        if price_diff <= gap:
            return

        sell_multiplier = int(price_diff / gap)
        if self._check_sell_multiplier_breach(sell_multiplier):
            return

        # Tentatively update the last value. We'll revert if the trade fails.
        if is_pe:
            self.nifty_pe_last_value += gap * sell_multiplier
        else:
            self.nifty_ce_last_value -= gap * sell_multiplier

        total_quantity = sell_multiplier * (self.strat_var_pe_quantity if is_pe else self.strat_var_ce_quantity)
        symbol_gap = self.strat_var_pe_symbol_gap if is_pe else self.strat_var_ce_symbol_gap
        temp_gap = symbol_gap

        while True:
            instrument = self._find_nifty_symbol_from_gap(option_type, current_price, gap=temp_gap)
            if not instrument:
                logger.warning(f"No suitable instrument found for {option_type} with gap {temp_gap}")
                break # Exit loop if no instrument found

            security_id = instrument['instrument_token']
            quote_response = self.broker.get_quote([security_id])

            if quote_response and security_id in quote_response and quote_response[security_id]['last_price'] >= self.strat_var_min_price_to_sell:
                # Found a suitable instrument, place the trade
                price = quote_response[security_id]['last_price']
                success = self._place_and_track_order(instrument, total_quantity, price)
                if success:
                    if is_pe: self.pe_reset_gap_flag = 1
                    else: self.ce_reset_gap_flag = 1
                else:
                    # Revert the last value if order placement fails
                    if is_pe: self.nifty_pe_last_value -= gap * sell_multiplier
                    else: self.nifty_ce_last_value += gap * sell_multiplier
                return # Exit after attempting trade

            # If premium is too low, try next strike
            logger.info(f"Premium for {instrument['tradingsymbol']} is too low, trying next strike.")
            temp_gap -= self.strike_difference
            if temp_gap <= 0:
                logger.warning(f"Could not find any {option_type} instrument with sufficient premium.")
                # Revert the last value update since no suitable instrument was found
                if is_pe: self.nifty_pe_last_value -= gap * sell_multiplier
                else: self.nifty_ce_last_value += gap * sell_multiplier
                break # Exit loop

    def _handle_pe_trade(self, current_price):
        self._trade_handler(current_price, "PE")

    def _handle_ce_trade(self, current_price):
        self._trade_handler(current_price, "CE")

    def _reset_reference_values(self, current_price):
        if (self.nifty_pe_last_value - current_price) > self.strat_var_pe_reset_gap and self.pe_reset_gap_flag:
            logger.info(f"Resetting PE value from {self.nifty_pe_last_value} to {current_price + self.strat_var_pe_reset_gap}")
            self.nifty_pe_last_value = current_price + self.strat_var_pe_reset_gap
            self.pe_reset_gap_flag = 0

        if (current_price - self.nifty_ce_last_value) > self.strat_var_ce_reset_gap and self.ce_reset_gap_flag:
            logger.info(f"Resetting CE value from {self.nifty_ce_last_value} to {current_price - self.strat_var_ce_reset_gap}")
            self.nifty_ce_last_value = current_price - self.strat_var_ce_reset_gap
            self.ce_reset_gap_flag = 0

    def _find_nifty_symbol_from_gap(self, option_type, ltp, gap):
        symbol_gap = -gap if option_type == "PE" else gap
        target_strike = ltp + symbol_gap

        df = self.instruments[self.instruments['instrument_type'] == option_type].copy()
        if df.empty:
            return None

        df['target_strike_diff'] = (df['strike'] - target_strike).abs()
        tolerance = self.strike_difference / 2
        df = df[df['target_strike_diff'] <= tolerance]

        if df.empty:
            logger.error(f"No instrument found for {option_type} within {tolerance} of {target_strike}")
            return None

        best = df.sort_values('target_strike_diff').iloc[0]
        return best.to_dict()

    def _log_stable_market(self, current_val):
        logger.info(
            f"Nifty under control. PE={self.nifty_pe_last_value:.2f}, CE={self.nifty_ce_last_value:.2f}, "
            f"Current={current_val:.2f}, PE Gap={self.strat_var_pe_gap}, CE Gap={self.strat_var_ce_gap}"
        )

if __name__ == "__main__":
    config_file = os.path.join(os.path.dirname(__file__), "configs/survivor.yml")
    with open(config_file, 'r') as f:
        config = yaml.safe_load(f)['default']

    def create_argument_parser():
        """Create and configure the argument parser with all options."""
        parser = argparse.ArgumentParser(
            description="Survivor Options Trading Strategy for Dhan HQ",
            formatter_class=argparse.RawTextHelpFormatter
        )

        # Group for credentials
        cred_group = parser.add_argument_group('Credentials')
        cred_group.add_argument('--client-id', type=str, help='Dhan Client ID. Can also be set via DHAN_CLIENT_ID environment variable.')
        cred_group.add_argument('--access-token', type=str, help='Dhan Access Token. Can also be set via DHAN_ACCESS_TOKEN environment variable.')

        # Group for core strategy parameters
        core_group = parser.add_argument_group('Core Strategy Parameters')
        core_group.add_argument('--expiry-date', type=str, help='Option series expiry date in YYYY-MM-DD format (e.g., "2025-01-30").')
        core_group.add_argument('--index-security-id', type=str, help='Dhan Security ID for the underlying index (Default: 13 for NIFTY 50).')

        # Group for gap parameters
        gap_group = parser.add_argument_group('Gap Parameters')
        gap_group.add_argument('--pe-gap', type=float, help='NIFTY upward movement threshold to trigger PE sells.')
        gap_group.add_argument('--ce-gap', type=float, help='NIFTY downward movement threshold to trigger CE sells.')
        gap_group.add_argument('--pe-reset-gap', type=float, help='Favorable movement threshold to reset PE reference value.')
        gap_group.add_argument('--ce-reset-gap', type=float, help='Favorable movement threshold to reset CE reference value.')

        # Group for strike selection
        strike_group = parser.add_argument_group('Strike Selection Parameters')
        strike_group.add_argument('--pe-symbol-gap', type=int, help='Distance below current price for PE strike selection.')
        strike_group.add_argument('--ce-symbol-gap', type=int, help='Distance above current price for CE selection.')

        # Group for quantity and risk
        risk_group = parser.add_argument_group('Quantity and Risk Management')
        risk_group.add_argument('--pe-quantity', type=int, help='Base quantity for PE option trades.')
        risk_group.add_argument('--ce-quantity', type=int, help='Base quantity for CE option trades.')
        risk_group.add_argument('--min-price-to-sell', type=float, help='Minimum option premium threshold for execution.')
        risk_group.add_argument('--sell-multiplier-threshold', type=float, help='Maximum allowed position multiplier.')

        # Group for order settings
        order_group = parser.add_argument_group('Order Settings')
        order_group.add_argument('--trans-type', type=str, choices=['BUY', 'SELL'], help='Transaction type for all orders.')
        order_group.add_argument('--order-type', type=str, choices=['MARKET', 'LIMIT'], help='Order type for placing trades.')
        order_group.add_argument('--product-type', type=str, choices=['NRML', 'INTRA', 'CNC'], help='Product type for orders.')

        # Group for starting points
        start_group = parser.add_argument_group('Starting Reference Points')
        start_group.add_argument('--pe-start-point', type=int, help='Initial PE reference value. If 0, uses current market price.')
        start_group.add_argument('--ce-start-point', type=int, help='Initial CE reference value. If 0, uses current market price.')

        return parser

    parser = create_argument_parser()
    args = parser.parse_args()

    for k, v in vars(args).items():
        if v is not None:
            config[k] = v

    client_id = config.get('client_id') or os.getenv("DHAN_CLIENT_ID")
    access_token = config.get('access_token') or os.getenv("DHAN_ACCESS_TOKEN")
    if not client_id or not access_token:
        logger.error("Dhan Client ID and Access Token must be provided.")
        sys.exit(1)

    if not config.get('expiry_date'):
         logger.error("Expiry date must be provided via --expiry-date or in survivor.yml.")
         sys.exit(1)

    broker = DhanBroker(client_id, access_token)
    order_tracker = OrderTracker()
    strategy = SurvivorStrategy(broker, config, order_tracker)

    def on_ticks(tick_data):
        logger.debug(f"Received tick: {tick_data}")
        strategy.on_ticks_update(tick_data)

    def on_connect(response):
        logger.info(f"Websocket connected successfully: {response}")

    broker.on_ticks = on_ticks
    broker.on_connect = on_connect

    instruments_to_subscribe = [(config['websocket_index_segment'], config['index_security_id'])]
    broker.connect_websocket(instruments_to_subscribe)

    logger.info("Strategy running... Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1) # Main thread sleeps, websocket thread handles ticks.
    except KeyboardInterrupt:
        logger.info("Shutdown requested. Stopping strategy...")
    finally:
        logger.info("STRATEGY SHUTDOWN COMPLETE")
