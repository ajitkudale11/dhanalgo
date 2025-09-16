import os
import pandas as pd
from dhanhq import DhanContext, dhanhq, MarketFeed
from logger import logger
import threading
import time

class DhanBroker:
    """
    Broker class for interacting with the Dhan HQ API.
    This class is designed to be a drop-in replacement for the ZerodhaBroker,
    providing a consistent interface for the trading strategy.
    """

    def __init__(self, client_id, access_token):
        """
        Initializes the DhanBroker.
        Args:
            client_id (str): The client ID for Dhan API authentication.
            access_token (str): The access token for Dhan API authentication.
        """
        logger.info("Initializing DhanBroker...")
        self.dhan_context = DhanContext(client_id, access_token)
        self.api = dhanhq(self.dhan_context)
        self.instruments_df = None
        self.websocket = None

        # Callbacks - to be assigned from the main script
        self.on_ticks = None
        self.on_connect = None
        self.on_order_update = None
        logger.info("DhanBroker initialized successfully.")

    def download_instruments(self, exchange_segment="NSE_FNO"):
        """
        Downloads all F&O instruments from Dhan for a given segment and stores them in a pandas DataFrame.
        """
        logger.info(f"Downloading F&O instruments for segment: {exchange_segment}...")
        try:
            # fetch_security_list returns a list of dictionaries
            instruments_list = self.api.fetch_security_list(exchange_segment)
            df = pd.DataFrame(instruments_list)

            # Rename columns to match the format expected by the strategy
            # Assuming standard column names from Dhan API response
            column_mapping = {
                'SEM_TRADING_SYMBOL': 'tradingsymbol',
                'SEM_STRIKE_PRICE': 'strike',
                'SEM_OPTION_TYPE': 'instrument_type',
                'SEM_EXPIRY_DATE': 'expiry',
                'SEM_INSTRUMENT_NAME': 'name',
                'SECURITY_ID': 'instrument_token' # Using instrument_token to match Zerodha's key
            }
            df = df.rename(columns=column_mapping)

            # Filter for necessary columns and set instrument_token as index
            required_cols = ['tradingsymbol', 'instrument_token', 'strike', 'instrument_type', 'expiry', 'name']
            self.instruments_df = df[required_cols].copy()

            # Data type conversions
            self.instruments_df['strike'] = pd.to_numeric(self.instruments_df['strike'], errors='coerce')
            self.instruments_df['expiry'] = pd.to_datetime(self.instruments_df['expiry'], errors='coerce')

            logger.info(f"Successfully downloaded and processed {len(self.instruments_df)} instruments.")
        except Exception as e:
            logger.error(f"Failed to download instruments from Dhan: {e}")
            self.instruments_df = pd.DataFrame()

    def get_quote(self, security_ids, exchange_segment='NSE_FNO'):
        """
        Fetches the quote for a given list of security_ids.

        Args:
            security_ids (list): A list of security IDs.
            exchange_segment (str): The exchange segment (e.g., 'NSE_FNO', 'IDX_I').

        Returns:
            dict: A dictionary containing quote data, keyed by security_id.
        """
        logger.debug(f"Fetching quote for security_ids: {security_ids}")
        try:
            # The get_quotes API expects a list of tuples (exchange, security_id)
            securities = [(exchange_segment, sid) for sid in security_ids]
            quote_data = self.api.get_quotes(securities)

            if quote_data and quote_data['status'] == 'success':
                # Reformat the response to match what the strategy expects
                formatted_quotes = {}
                for item in quote_data['data']:
                    # Use security_id as the key, similar to how the strategy might use instrument_token
                    formatted_quotes[item['securityId']] = {
                        'last_price': item['ltp']
                    }
                return formatted_quotes
            else:
                logger.warning(f"Could not fetch quote. Response: {quote_data}")
                return None
        except Exception as e:
            logger.error(f"Error fetching quote from Dhan: {e}")
            return None

    def place_order(self, security_id, exchange_segment, transaction_type, quantity, order_type, product_type, price=0):
        """
        Places an order on Dhan.
        """
        logger.info(f"Placing order for security_id {security_id} x {quantity}...")
        try:
            # Map string parameters to Dhan API constants
            trans_type_map = {'BUY': self.api.BUY, 'SELL': self.api.SELL}
            order_type_map = {'MARKET': self.api.MARKET, 'LIMIT': self.api.LIMIT}
            product_type_map = {'NRML': self.api.NRML, 'INTRA': self.api.INTRA, 'CNC': self.api.CNC}

            order_response = self.api.place_order(
                security_id=str(security_id),
                exchange_segment=exchange_segment,
                transaction_type=trans_type_map[transaction_type],
                quantity=quantity,
                order_type=order_type_map[order_type],
                product_type=product_type_map[product_type],
                price=price
            )

            if order_response and order_response['status'] == 'success':
                order_id = order_response['data']['orderId']
                logger.info(f"Successfully placed order. Order ID: {order_id}")
                return order_id
            else:
                error_msg = order_response.get('remarks', {}).get('message', 'Unknown error')
                logger.error(f"Order placement failed: {error_msg}")
                return None
        except Exception as e:
            logger.error(f"Exception placing order on Dhan: {e}")
            return None

    def _websocket_listener(self):
        """
        Internal method to run in a thread and listen for websocket data.
        """
        if not self.websocket:
            logger.error("Websocket not initialized.")
            return

        logger.info("Websocket listener thread started.")
        # The on_connect callback is called by the library upon successful connection
        self.websocket.on_connect = self.on_connect

        while True:
            try:
                # This is a blocking call internally handled by the library's run_forever
                self.websocket.run_forever()
                # In dhanhq, data is pushed via callbacks, so we just need to keep the connection alive.
                # Let's check if on_ticks is assigned and use it as the callback.
                time.sleep(1) # Keep the thread alive
            except Exception as e:
                logger.error(f"Websocket error: {e}. Reconnecting...")
                time.sleep(5)


    def connect_websocket(self, instruments):
        """
        Connects to the Dhan websocket for market data using a callback approach.

        Args:
            instruments (list): A list of tuples for subscription, e.g.,
                                [(1, "13"), (0, "52175")] for (exchange, security_id)
        """
        logger.info("Connecting to Dhan websocket...")
        if not self.on_ticks:
            logger.error("on_ticks callback is not assigned. Cannot connect to websocket.")
            return

        try:
            self.websocket = MarketFeed(
                client_id=self.dhan_context.client_id,
                access_token=self.dhan_context.access_token,
                instruments=instruments,
                on_tick=self.on_ticks, # Assign the callback directly
                on_connect=self.on_connect
            )

            # The library's internal loop will call the callbacks.
            # We just need to start it.
            self.websocket.connect()
            logger.info("Dhan websocket connected.")

        except Exception as e:
            logger.error(f"Failed to connect to Dhan websocket: {e}")
