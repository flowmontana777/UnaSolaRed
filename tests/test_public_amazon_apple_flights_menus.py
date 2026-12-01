import unittest
from pathlib import Path


SOURCE = (Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8")


def function_block(name, next_name):
    start = SOURCE.index(f"def {name}(")
    end = SOURCE.index(chr(10) + chr(10) + f"def {next_name}(", start)
    return SOURCE[start:end]


class PublicAmazonAppleFlightsMenuTests(unittest.TestCase):
    def test_amazon_menu_keeps_customer_request_call_and_information_routes(self):
        menu = function_block("amazon_menu", "apple_menu")
        self.assertIn('callback_data="amazon_have"', menu)
        self.assertIn('more_button("amazon")', menu)
        self.assertIn('url="https://t.me/flowmontana777"', menu)
        self.assertIn('back_button()', menu)

    def test_apple_menu_keeps_both_customer_options_and_contact_route(self):
        menu = function_block("apple_menu", "flights_menu")
        self.assertIn('callback_data="apple_have"', menu)
        self.assertIn('callback_data="apple_info"', menu)
        self.assertIn('url="https://t.me/flowmontana777"', menu)
        self.assertIn('back_button()', menu)

    def test_flights_menu_keeps_request_information_and_back_routes(self):
        menu = function_block("flights_menu", "remittances_menu")
        self.assertIn('callback_data="flight_request"', menu)
        self.assertIn('callback_data="more_flights"', menu)
        self.assertIn('back_button()', menu)

    def test_information_handler_maps_amazon_apple_and_flights(self):
        marker = 'if choice.startswith("more_"):'
        start = SOURCE.index(marker)
        end = SOURCE.index('if choice.startswith("remit_action_"):', start)
        handler = SOURCE[start:end]
        self.assertIn('"amazon": "Información sobre Amazon"', handler)
        self.assertIn('"apple": "Información sobre Apple"', handler)
        self.assertIn('"flights": "Información sobre vuelos"', handler)

    def test_customer_callbacks_keep_their_request_destinations(self):
        marker = 'if choice == "amazon_have":'
        start = SOURCE.index(marker)
        end = SOURCE.index('# ENVIOS Y REMESAS', start)
        handler = SOURCE[start:end]
        self.assertIn('ask_for_details(query, context, "Amazon - Tengo Amazon")', handler)
        self.assertIn('ask_for_details(query, context, "Apple - Tengo Apple")', handler)
        self.assertIn('"Apple - Tengo Apple, necesito más información"', handler)
        self.assertIn('ask_for_details(query, context, "Solicitud de vuelo")', handler)


if __name__ == "__main__":
    unittest.main()
