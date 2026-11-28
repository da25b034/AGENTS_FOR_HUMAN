import unittest
from backend.rescue.routing import quotes
from backend.rescue.workflow import Problem


class Routing(unittest.TestCase):
    def test_both_legs_and_no_route(self):
        class Response:
            def raise_for_status(self):pass
            def json(self):return {"code":"Ok","durations":[[300,900,None],[0,720,None]]}
        class Client:
            def get(self,url,**kwargs):
                self.url=url;return Response()
        client=Client()
        vendor={"location":[28.6,77.2]}
        rider={"id":"r","location":[28.5,77.1]}
        ngos=[{"id":"n","location":[28.7,77.3]},{"id":"far","location":[28.8,77.4]}]
        choices=quotes("https://route.example",vendor,[rider],ngos,client)
        self.assertEqual(set(choices),{"r|n"})
        self.assertEqual((choices["r|n"]["pickup_minutes"],choices["r|n"]["delivery_minutes"]),(7,14))
        self.assertIn("77.100000,28.500000;77.200000,28.600000",client.url)
