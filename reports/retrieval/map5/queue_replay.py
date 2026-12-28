"""Offline dispatch simulation. No media, broker, production data or cloud calls."""
import sqlite3
from statistics import median
from assethub_backend.queue.batches import import_slots


def replay(split, frames_per_video=7):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE items(id INTEGER PRIMARY KEY,run INTEGER,state TEXT,path TEXT,due INTEGER)')
    db.executemany("INSERT INTO items VALUES(?,1,'pending',?,0)",
                   [(n,'a.mp4' if n<=20 else 'a.jpg') for n in range(1,101)])
    run = dict(id=1,workers=4)
    start, finished, reading, analysis, indexing = {}, {}, {}, {}, {}
    # A single outbound clock issues at most one request per simulated second.
    # Assume 1s preparation, 5s image and 20s video recognition, 1s per embedding.
    awaiting_analysis, awaiting_index = [], []
    clock = 0
    def issue(now):
        nonlocal clock
        clock = max(clock,now)+1
        return clock-1

    def set_state(i,state):
        db.execute('UPDATE items SET state=? WHERE id=?',(state,i))

    for now in range(2000):
        for i,(due,left) in list(indexing.items()):
            if due>now:continue
            if left:
                indexing[i]=(issue(now)+1,left-1)
            else:
                finished[i]=now-start[i]
                set_state(i,'ready')
                del indexing[i]
        for i,due in list(analysis.items()):
            if due<=now:
                set_state(i,'index')
                awaiting_index.append(i)
                del analysis[i]
        while awaiting_index and len(indexing)<8:
            i=awaiting_index.pop(0)
            indexing[i]=(issue(now)+1,frames_per_video-1 if i<=20 else 0)
        for i,due in list(reading.items()):
            if due<=now:
                set_state(i,'analysis')
                awaiting_analysis.append(i)
                del reading[i]
        while awaiting_analysis and len(analysis)<8:
            i=awaiting_analysis.pop(0)
            analysis[i]=issue(now)+20 if i<=20 else now+1
        if len(finished)==100:
            db.close()
            return median(finished[i] for i in range(21,101)),now
        if split:
            rows=import_slots(db,run,now)
        else:
            rows=db.execute("""SELECT id FROM items WHERE state IN ('reading','pending')
                               ORDER BY state='reading' DESC,id LIMIT 4""").fetchall()
        for row in rows:
            i=row['id']
            if i not in reading:
                start[i]=now
                set_state(i,'reading')
                reading[i]=now+1 if i<=20 else issue(now+1)+5
        assert len(reading)<=4
    raise RuntimeError('queue did not drain')


if __name__=='__main__':
    for frames in (4,7,8):
        print(frames,'FIFO',replay(False,frames),'split',replay(True,frames))
