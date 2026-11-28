"""Shadow benchmark: exact small-batch matching versus arrival-order greedy."""
from functools import lru_cache
from random import Random
from statistics import median
from time import perf_counter


def evaluate(jobs,capacities,edges,exact):
    """One batch per rider; shared recipient capacities. Optimize meals then travel minutes."""
    @lru_cache(None)
    def visit(i,used,capacity):
        if i==len(jobs):
            return (0,0)
        options=[e for e in edges[i] if not used & (1<<e[1]) and capacity[e[2]]>=jobs[i]]
        if not exact:
            options=sorted(options)[:1]
        scores=[]
        if exact or not options:
            scores.append(visit(i+1,used,capacity))
        for minutes,rider,ngo in options:
            remaining=list(capacity)
            remaining[ngo]-=jobs[i]
            rescued,cost=visit(i+1,used|(1<<rider),tuple(remaining))
            scores.append((rescued+jobs[i],cost-minutes))
        return max(scores)
    return visit(0,0,tuple(capacities))


def main():
    rng=Random(34)
    total=[0,0];wins=0;timings=[]
    for _ in range(200):
        jobs=[rng.randrange(10,66,5) for _ in range(6)]
        capacity=[rng.randrange(20,91,5) for _ in range(3)]
        limits=[rng.randint(25,80) for _ in jobs]
        edges=[]
        for deadline in limits:
            candidates=[]
            for rider in range(4):
                for ngo in range(3):
                    eta=rng.randint(8,65)
                    if eta+10<=deadline:
                        candidates.append((eta,rider,ngo))
            edges.append(candidates)
        a=evaluate(jobs,capacity,edges,False)
        start=perf_counter()
        b=evaluate(jobs,capacity,edges,True)
        timings.append((perf_counter()-start)*1000)
        assert b>=a
        wins+=b[0]>a[0];total[0]+=a[0];total[1]+=b[0]
    print(f'200 synthetic batches, 1200 offers. Greedy: {total[0]} meals. Exact: {total[1]} meals.')
    print(f'Exact improved meal count in {wins} batches; median solve {median(timings):.2f} ms; maximum {max(timings):.2f} ms.')
if __name__=="__main__":
    main()
