"""Exercise the persistent SQLite command path with overlapping reservations."""
from concurrent.futures import ThreadPoolExecutor
from statistics import median,quantiles
from tempfile import TemporaryDirectory
from time import perf_counter
from backend.rescue.signal import extract
from backend.rescue.store import SQLite,transact
from backend.rescue.workflow import command,intake,seed


def main():
    samples=[]
    with TemporaryDirectory() as temp:
        store=SQLite(temp+"/db")
        for i in range(10):
            scope="demo/"+str(i);transact(store,scope,seed)
            def send(number):
                t=perf_counter()
                result=command(store,scope,"donor",str(number),{"amount":45},
                    lambda u:intake(u,"vendor_1",extract("45 meals in 60 minutes"),"donor"))
                return result["status"],1000*(perf_counter()-t)
            with ThreadPoolExecutor(max_workers=12) as pool:
                rows=list(pool.map(send,range(24)))
            assert sum(status=="ASSIGNED" for status,_ in rows)==1
            assert store.read(scope,"ngo/ngo_2")[1]["remaining"]==35
            samples.extend(t for _,t in rows)
    print(f'{len(samples)} independent commands, 10 rounds, 12 threads, exactly 10 assignments.')
    print(f'Command latency p50 {median(samples):.1f} ms; p95 {quantiles(samples,n=20)[18]:.1f} ms. Includes waiting for persistence.')
if __name__=="__main__":main()
