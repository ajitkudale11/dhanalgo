from logger import logger

class OrderTracker:
    """
    A simple class to track orders placed by the strategy.
    """
    def __init__(self):
        self.orders = []
        logger.info("OrderTracker initialized.")

    def add_order(self, order_details):
        """
        Adds an order to the tracking list.

        Args:
            order_details (dict): A dictionary containing details of the placed order.
        """
        self.orders.append(order_details)
        logger.info(f"Order tracked: {order_details}")

    def get_all_orders(self):
        """
        Returns all tracked orders.
        """
        return self.orders
