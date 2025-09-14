import time
import datetime
import traceback
import copy
from Dhan_Tradehull import Tradehull
import pandas as pd
import xlwings as xw

# === CONFIG ===
client_code = "client_code"
token_id = "token_id"
bot_token = "bot_token"
receiver_chat_id = "receiver_chat_id"
watchlist = ['SENSEX']

# === INIT ===
tsl = Tradehull(client_code, token_id)

single_order = {
    'name': None, 'date': None, 'entry_time': None, 'exit_time': None,
    'atm_ce': None, 'atm_pe': None,
    'ce_entry': None, 'pe_entry': None,
    'ce_trigger': None, 'pe_trigger': None,
    'ce_limit': None, 'pe_limit': None,
    'qty': None, 'ce_sl_hit': False, 'pe_sl_hit': False,
    'reentered': False, 'traded': None
}
orderbook = {sym: copy.deepcopy(single_order) for sym in watchlist}
completed_orders = []

# === Excel Init ===
try:
    wb = xw.Book('Live Trade Data.xlsx')
    live_Trading = wb.sheets['Live_Trading']
    completed_orders_sheet = wb.sheets['completed_orders']
    live_Trading.range("A2:Z100").value = None
    completed_orders_sheet.range("A2:Z100").value = None
except Exception as e:
    print("Excel Initialization Failed:", e)
    raise


# === Helper Functions ===
def sanitize(data):
    return pd.DataFrame([
        {k: str(v) if isinstance(v, (dict, list)) else v for k, v in val.items()}  # noqa: E501
        for val in data.values()
    ])


def sanitize_list(data):
    return pd.DataFrame([
        {k: str(v) if isinstance(v, (dict, list)) else v for k, v in val.items()}  # noqa: E501
        for val in data
    ])


def place_straddle(name):
    atm_ce, atm_pe, strike = tsl.ATM_Strike_Selection(name, Expiry=0)
    qty = tsl.get_lot_size(atm_ce)

    ltps = tsl.get_ltp_data([atm_ce, atm_pe])
    ce_ltp = ltps[atm_ce]
    pe_ltp = ltps[atm_pe]

    tsl.order_placement(atm_ce, 'NFO', qty, 0, 0, 'MARKET', 'SELL', 'MIS')
    tsl.order_placement(atm_pe, 'NFO', qty, 0, 0, 'MARKET', 'SELL', 'MIS')
    time.sleep(1)

    ce_trigger = round(ce_ltp * 1.4, 2)
    pe_trigger = round(pe_ltp * 1.4, 2)
    ce_limit = round(ce_trigger + 5, 2)
    pe_limit = round(pe_trigger + 5, 2)

    return {
        'atm_ce': atm_ce, 'atm_pe': atm_pe,
        'ce_entry': ce_ltp, 'pe_entry': pe_ltp,
        'ce_trigger': ce_trigger, 'pe_trigger': pe_trigger,
        'ce_limit': ce_limit, 'pe_limit': pe_limit,
        'qty': qty
    }


# === Main Loop ===
while True:
    try:
        now = datetime.datetime.now()
        current_time = now.time()

        if current_time < datetime.time(9, 19):
            print(f"Waiting for 9:19 AM... {current_time}")
            time.sleep(10)
            continue

        if current_time > datetime.time(14, 59):
            print("Time to exit all positions at 2:59 PM.")
            for sym in watchlist:
                if orderbook[sym]['traded'] == "yes":
                    qty = orderbook[sym]['qty']
                    tsl.order_placement(
                        orderbook[sym]['atm_ce'], 'NFO', qty, 0, 0,
                        'MARKET', 'BUY', 'MIS'
                    )
                    tsl.order_placement(
                        orderbook[sym]['atm_pe'], 'NFO', qty, 0, 0,
                        'MARKET', 'BUY', 'MIS'
                    )
                    orderbook[sym]['exit_time'] = str(current_time)[:8]
                    completed_orders.append(orderbook[sym])
                    orderbook[sym] = copy.deepcopy(single_order)
            completed_orders_sheet.range('A1').value = sanitize_list(
                completed_orders
            )
            tsl.send_telegram_alert(
                "✅ All positions exited at 2:59 PM.",
                receiver_chat_id, bot_token
            )
            print("Day complete. All trades exited.")
            break

        for name in watchlist:
            # Update Excel
            live_Trading.range('A1').value = sanitize(orderbook)
            completed_orders_sheet.range('A1').value = sanitize_list(
                completed_orders
            )

            # Entry
            if orderbook[name]['traded'] is None and \
               current_time >= datetime.time(9, 19):
                print(f"📌 Placing initial straddle for {name} at 9:19 AM")
                order = place_straddle(name)
                order.update({
                    'name': name,
                    'date': str(now.date()),
                    'entry_time': str(current_time)[:8],
                    'traded': "yes"
                })
                orderbook[name] = order
                tsl.send_telegram_alert(
                    f"🚀 Straddle Entry done for {name}\n{order}",
                    receiver_chat_id, bot_token
                )

            # SL Check
            if orderbook[name]['traded'] == "yes":
                ltps = tsl.get_ltp_data([
                    orderbook[name]['atm_ce'], orderbook[name]['atm_pe']
                ])
                ce_ltp = ltps[orderbook[name]['atm_ce']]
                pe_ltp = ltps[orderbook[name]['atm_pe']]

                if not orderbook[name]['ce_sl_hit'] and \
                   ce_ltp >= orderbook[name]['ce_trigger']:
                    # Exit position with a market order as SL is triggered
                    tsl.order_placement(
                        orderbook[name]['atm_ce'], 'NFO',
                        orderbook[name]['qty'], 0, 0, 'MARKET', 'BUY', 'MIS'
                    )
                    orderbook[name]['ce_sl_hit'] = True
                    tsl.send_telegram_alert(
                        f"⚠️ CE SL Triggered for {name} at {ce_ltp}",
                        receiver_chat_id, bot_token
                    )

                if not orderbook[name]['pe_sl_hit'] and \
                   pe_ltp >= orderbook[name]['pe_trigger']:
                    # Exit position with a market order as SL is triggered
                    tsl.order_placement(
                        orderbook[name]['atm_pe'], 'NFO',
                        orderbook[name]['qty'], 0, 0, 'MARKET', 'BUY', 'MIS'
                    )
                    orderbook[name]['pe_sl_hit'] = True
                    tsl.send_telegram_alert(
                        f"⚠️ PE SL Triggered for {name} at {pe_ltp}",
                        receiver_chat_id, bot_token
                    )

                # Re-entry
                if (orderbook[name]['ce_sl_hit'] and
                        orderbook[name]['pe_sl_hit'] and
                        not orderbook[name]['reentered'] and
                        current_time < datetime.time(14, 0)):
                    print("🔁 Both legs SL hit. Re-entering new straddle.")
                    # Archive the completed trade with an exit time
                    order_to_complete = orderbook[name].copy()
                    order_to_complete['exit_time'] = str(current_time)[:8]
                    completed_orders.append(order_to_complete)
                    new_order = place_straddle(name)
                    new_order.update({
                        'name': name,
                        'date': str(now.date()),
                        'entry_time': str(current_time)[:8],
                        'traded': "yes",
                        'reentered': True
                    })
                    orderbook[name] = new_order
                    tsl.send_telegram_alert(
                        f"🔁 Re-entry done for {name}",
                        receiver_chat_id, bot_token
                    )

        time.sleep(2)

    except Exception as e:
        error_msg = f"❌ ERROR: {str(e)}\n{traceback.format_exc()}"
        print(error_msg)
        tsl.send_telegram_alert(error_msg, receiver_chat_id, bot_token)
        time.sleep(5)
