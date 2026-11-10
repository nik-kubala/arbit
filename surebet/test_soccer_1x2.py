"""Regression: football result alerts use three independent 1/X/2 bets."""
from datetime import datetime, timezone
from .arbitrage import find_surebets, alternative
from .models import Event, Quote
from .notifier import format_message, format_alt


def run():
    for books in [('Bet365','Bet365','FortunaSK'),('Bet365','FortunaSK','Bet365'),
                  ('Bet365','FortunaSK','NikeSK')]:
        e=Event('test','soccer','league','Home','Away',datetime.now(timezone.utc))
        for outcome,book in zip(('home','draw','away'),books):
            e.add_quote('h2h',outcome,Quote(book,3.2))
            e.add_quote('h2h',outcome,Quote('Backup',3.1))
        e.add_quote('dc','12',Quote('Bet365',8.5))
        e.add_quote('dc','1X',Quote('Bet365',8.5))
        e.add_quote('dc','X2',Quote('Bet365',8.5))
        bets=find_surebets([e],100,0,30)
        assert len(bets)==1 and bets[0].market=='h2h'
        sb=bets[0]
        assert [l.bookmaker for l in sb.legs]==list(books)
        assert {l.outcome for l in sb.legs}=={'home','draw','away'}
        assert abs(sum(l.stake for l in sb.legs)-100)<0.02
        assert min(l.stake*l.price for l in sb.legs)>100
        text=format_message(sb)
        assert text.index('1 – Domáci')<text.index('X – Remíza')<text.index('2 – Hostia')
        assert '12 (' not in text
        alt=alternative(sb)
        assert alt and len(alt.legs)==3 and alt.market=='h2h'
        assert 'X – Remíza' in format_alt(alt,'Backup')
    e=Event('missing','soccer','','Home','Away',datetime.now(timezone.utc))
    e.add_quote('h2h','home',Quote('Bet365',2.2));e.add_quote('h2h','away',Quote('NikeSK',2.2))
    assert find_surebets([e],100,0,30)==[], 'Missing draw must not produce a football result alert'
    print('Football 1/X/2, repeated bookmakers, separate stakes, backup and missing draw: OK')

if __name__=='__main__': run()
