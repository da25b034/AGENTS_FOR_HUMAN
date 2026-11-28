import tempfile
import unittest
from backend.rescue.store import Conflict,SQLite,Unit,transact


class Repository(unittest.TestCase):
    def setUp(self):
        root=tempfile.TemporaryDirectory();self.addCleanup(root.cleanup)
        self.db=SQLite(root.name+"/data");self.scope="scope"

    def test_pagination_and_prefix_isolation(self):
        def fill(u):
            for i in range(5):
                u.put(f"r/{i}",{"id":i,"lat":28.615})
            u.put("s/1",{"id":99})
        transact(self.db,self.scope,fill)
        a=list(self.db.rows(self.scope,"r/",2,True))
        b=list(self.db.rows(self.scope,"r/",2,True,a[-1][0]))
        self.assertEqual([v["id"] for _,_,v in a+b],[4,3,2,1])
        self.assertEqual(a[0][2]["lat"],28.615)

    def test_conflict_rolls_back_every_write(self):
        one=Unit(self.db,self.scope);one.put("a",1);one.put("b",1)
        transact(self.db,self.scope,lambda u:u.put("b",2))
        with self.assertRaises(Conflict):self.db.commit(one)
        self.assertIsNone(self.db.read(self.scope,"a"))
        self.assertEqual(self.db.read(self.scope,"b")[1],2)

    def test_read_your_writes_and_removal(self):
        def modify(u):
            u.put("r/1",{"id":1});u.put("r/2",{"id":2})
            self.assertEqual(len(list(u.rows("r/"))),2)
        transact(self.db,self.scope,modify)
        transact(self.db,self.scope,lambda u:u.remove("r/1"))
        self.assertIsNone(self.db.read(self.scope,"r/1"))
