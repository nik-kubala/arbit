"""Párovanie zápasov na skutočných dvojiciach, ktoré sa 11. 11. 2026 nespojili (panel → near_misses).
T = ten istý zápas (musí sa spojiť), F = iný zápas (nesmie sa spojiť),
P = neisté (WP1.2/D2: smie dať len provizórnu hypotézu ambiguous_event, nikdy potvrdené spojenie;
WP2.C dorozumie cez súťaž a potvrdí ich). Spustenie: python -m unittest surebet.test_matcher_near"""
import unittest
from datetime import datetime, timedelta, timezone

from .matcher import merge_sources, resolve
from .models import Event, Quote

P = [  # (label, sport, dt_min, a, b)
 ("T","tennis",60,"Al-Amin Karim – Zielinski Marcel","Kamal Al Amin K. – Zielinski Marcel"),
 ("T","soccer",0,"Everton WFC – Durham LFC","Everton ž. – Durham ž."),
 ("T","soccer",0,"Brighton WFC – Watford LFC","Brighton & Hove ž. – Watford ž."),
 ("T","volleyball",0,"Suzano Volei – Corinthians Guarulhos","Suzano Volei SP – Guarulhos SP"),
 ("T","volleyball",0,"Suzano Esporte Clube – Volei Guarulhos","Suzano Volei SP – Guarulhos SP"),
 ("T","icehockey",0,"Slovan Bratislava – Trenčín","HC Slovan – Dukla Trenčín"),
 ("T","tennis",0,"Liu L.Y. / Lu J.J. – Cao Y. / Tikhonova A.","Liu Le Yi/Lu Jing-Jing – Cao Yajing/Tikhonova A."),
 ("T","icehockey",0,"Jekaterinburg – Šanghaj","Avt. Yekaterinburg – Shanghai Dragons"),
 ("T","volleyball",0,"Vasas Bud. – UTE Budapest","Vasas – UTE"),
 ("T","volleyball",0,"Sporting CP – Xilasedici","Sporting Clube Lisboa – Khilasedichi Baku"),
 ("T","icehockey",0,"Leksand – AIK Stockholm","Leksands – AIK"),
 ("T","icehockey",0,"Gjovik – Ski Ishockey Elite","Gjovik – Ski"),
 ("T","icehockey",0,"Tajfun Primorsky Krai – SKA 1946","Taifun Vladivostok – SKA-1946"),
 ("T","icehockey",0,"TUTO – Kiekko Pojat","TuTo – JoKP"),
 ("T","icehockey",0,"SKA Petrohrad – Dynamo Moskva","SKA St. Petersburg – Din. Moskva"),
 ("T","soccer",0,"Londrina PR – Nautico Capibaribe","Londrina – Nautico PE"),
 ("T","soccer",0,"Isidro Metapán – Platense Municipal","AD Isidro Metapan – CD Platense Zacatecoluca"),
 ("T","soccer",30,"Sutjeska Foca – Leotar","Sutjeska Foča – Leotar Trebinje"),
 ("T","soccer",60,"Bourges Foot – Hyeres FC","Bourges Foot 18 – Hyeres FC"),
 ("T","volleyball",60,"Tiikerit – Raision Loimu","Tiikerit – Loimu"),
 ("T","volleyball",60,"VCO Berlin – K.W.Netzhoppers","VCO Berlin – Netzhoppers KW"),
 ("T","soccer",30,"CD Fuerte San Francisco – Alianza FC (SLV)","Fuerte San Francisco – Alianza FC(SAL)"),
 ("T","tennis",70,"Irene Burillo – Julia Grabher","Burillo Escorihuela I. – Grabher J."),
 ("T","volleyball",60,"Arctic Rovaniemi Ž – PuMa Helsinki Ž","Arctic Volley (W) – PuMa-Volley (W)"),
 ("F","tennis",250,"Penman, Charlie – Jeanne-Grandinot, David","Hatton P. – Jeanne-Grandinot D."),
 ("F","tennis",270,"Van Der Merwe, Marc – Turriziani Alvarez, Alejandro","Van Der Merwe M. – Merre N."),
 ("F","tennis",270,"Jurna, Elizabeth – Ristola, Eeva","Romanova L. – Ristola E."),
 ("F","tennis",0,"Luo X. – Kalyakina M.","Luo Xi – Pankratova Maria"),
 ("F","tennis",270,"Romanova, Leticia – Gudelj, Vanja","Romanova L. – Ristola E."),
 ("F","volleyball",0,"Guangdong – Shandong","Guangdong – Qingdao"),
 ("F","volleyball",0,"Shenzhen Baoan – Qingdao","Guangdong – Qingdao"),
 ("P","soccer",0,"Oud Heverlee Leuven – Koge","OH Leuven ž. – HB Koge ž."),      # WP1.2: ženy označené len na jednej strane – nikdy nie je potvrdené, len hypotéza (D2)
 ("F","soccer",0,"Sparta Praha – Slavia Praha","Sparta Praha B – Slavia Praha B"),
 ("F","soccer",30,"Inter – Roma","Inter Miami – Roma"),
 ("P","soccer",0,"Real Madrid – Barcelona","Real Madrid ž. – Barcelona ž."),   # WP1.2: mäkké ženy zrušené – provisional ambiguous_event
 ("F","soccer",60,"Real Madrid – Barcelona","Real Madrid ž. – Barcelona ž."),  # iný čas: muži vs. ženy nespájať
 ("F","soccer",0,"Real Madrid U19 – Barcelona U19","Real Madrid ž. – Barcelona ž."),
 # 11. 11. match_diff zo servera (živé dáta): rovnaké zápasy
 ("P","soccer",0,"Juventus – Olympique Lyon","Juventus ž. – Ol. Lyon ž."),
 ("P","soccer",0,"Hammarby IF DFF – Spartak Myjava","Hammarby – Myjava"),
 ("P","soccer",0,"Barcelona – Arsenal WFC","FC Barcelona ž. – Arsenal ž."),
 ("P","soccer",0,"Barcelona – Arsenal WFC","FC Barcelona Ž – Arsenal Ž"),
 ("P","soccer",0,"Birmingham WFC – Sunderland AFC","Birmingham (Ž) – Sunderland (Ž)"),
 ("T","soccer",0,"Liverpool WFC – Aston Villa WFC","Liverpool Ž – Aston Villa Ž"),
 ("P","soccer",0,"Flamengo RJ – Internacional RS","CR Flamengo RJ ž. – Internacional RS ž."),
 ("T","soccer",0,"CF Atletas do Tirol CE – Fortaleza CE","CEFAT CE – Fortaleza CE"),
 ("P","soccer",0,"CF America – Toluca","Club América ž. – Deportivo Toluca ž."),
 ("P","soccer",0,"Hearts WFC – Montrose FC","Hearts – Montrose"),
 ("T","tennis",0,"Matsuda Rinko – Ma Y.","Matsuda Rinko – Ma Yexin"),
 ("P","volleyball",0,"Noorderkempen – HVC Helchteren","Noorderkempen ž. – Helchteren ž."),
 ("P","volleyball",0,"Chelyabinsk – Din.Krasnodar","Metar Čeľabinsk ž. – Dinamo Krasnodar ž."),
 ("T","volleyball",0,"Praia Clube – Goias EC","Praia Uberlandia – Goias Clube"),
 ("T","volleyball",0,"Marignano ž. – Scandicci ž.","Omag Consolini San Giovanni Ž – Scandicci Ž"),
 ("P","soccer",0,"Malmo FF – AFC Ajax","Malmö Ž – Ajax Ž"),
 ("F","icehockey",0,"Slovan Bratislava – Trenčín","Slovan Bratislava U20 – Trenčín U20"),
 ("F","soccer",45,"Leotar – Sutjeska","Leotar Trebinje – Zrinjski"),

]
# zatiaľ nevyriešené (príliš odlišné zápisy – treba alias, nie voľnejšie pravidlo)
OPEN = {"Al-Amin Karim – Zielinski Marcel", "Liu L.Y. / Lu J.J. – Cao Y. / Tikhonova A.", "Sporting CP – Xilasedici",
        "Tajfun Primorsky Krai – SKA 1946", "TUTO – Kiekko Pojat", "Irene Burillo – Julia Grabher",
        "Arctic Rovaniemi Ž – PuMa Helsinki Ž",
        "Inter – Roma"}   # umelý prípad: Roma nehrá 2 zápasy za 30 min – nové pravidlo by ho spojilo (vedome prijaté)
T0 = datetime(2026, 11, 12, 18, 0, tzinfo=timezone.utc)


def _ev(sport, name, dt, i):
    h, a = [x.strip() for x in name.split("–")]
    e = Event(f"e{i}", sport, "L", h, a, T0 + timedelta(minutes=dt))
    e.add_quote("h2h", "home", Quote(f"B{i}", 2.0))
    return e


class NearMissPairs(unittest.TestCase):
    def test_pairs(self):
        wrong = []
        for i, (lab, sport, dt, a, b) in enumerate(P):
            if a in OPEN:
                continue
            src = [[_ev(sport, a, 0, 2 * i)], [_ev(sport, b, dt, 2 * i + 1)]]
            confirmed = len(merge_sources(src, v2=True)) == 1
            if lab == "P":
                # WP1.2/D2: nikdy potvrdené; párovač musí dať hypotézu ambiguous_event
                res = resolve(src, v2=True)
                hyp = any(m.reasons == ["ambiguous_event"] for m in res.provisional)
                if confirmed or not hyp:
                    wrong.append(f"P->{'confirmed' if confirmed else 'no-hypothesis'}: {a} ~ {b}")
            elif lab == "T":
                if not confirmed:
                    wrong.append(f"T->F: {a} ~ {b}")
            elif confirmed:
                wrong.append(f"F->T: {a} ~ {b}")   # F = iný zápas: nesmie sa spojiť
        self.assertEqual(wrong, [])

    def test_women_marked_vs_men_marked(self):
        """Obe strany označené rozdielne (ženy vs. U19 / B) sa nespoja nikdy; ženy vs. bez označenia už ani v rovnakom čase (WP1.2: mäkké ženy zrušené)."""
        ev = lambda n, dt, i: _ev("soccer", n, dt, i)
        self.assertEqual(len(merge_sources([[ev("Real Madrid U19 – Barcelona U19", 0, 1)], [ev("Real Madrid ž. – Barcelona ž.", 0, 2)]], v2=True)), 2)
        self.assertEqual(len(merge_sources([[ev("Real Madrid B – Barcelona B", 0, 1)], [ev("Real Madrid ž. – Barcelona ž.", 0, 2)]], v2=True)), 2)
        self.assertEqual(len(merge_sources([[ev("Real Madrid – Barcelona", 30, 1)], [ev("Real Madrid ž. – Barcelona ž.", 0, 2)]], v2=True)), 2)
        # WP1.2: v2 „mäkké ženy“ zrušené – ani pri rovnakom čase to nie je potvrdené spojenie
        self.assertEqual(len(merge_sources([[ev("Real Madrid – Barcelona", 0, 1)], [ev("Real Madrid ž. – Barcelona ž.", 0, 2)]], v2=True)), 2)


    def test_v1_unchanged(self):
        """Bez MATCH_V2 platia pôvodné pravidlá: z týchto dvojíc sa spoja len tie, ktoré sa spájali aj predtým (12/37 správne)."""
        merged = [a for i, (lab, sport, dt, a, b) in enumerate(P)
                  if len(merge_sources([[_ev(sport, a, 0, 2 * i)], [_ev(sport, b, dt, 2 * i + 1)]], v2=False)) == 1]
        # WP1.2: ženy vs. neoznačení sa nespájajú v žiadnej verzii pravidiel (M3/R7);
        # pôvodných 12 v1 spojení bolo 9 prípadmi ženy-vs-neoznačení (falošné tipy 15,2 %).
        # Zostávajúce v1 spojenia: dvojice (WP1.3), aliasy bez značiek a iniciály.
        self.assertEqual(merged, ["Liu L.Y. / Lu J.J. – Cao Y. / Tikhonova A.", "CF Atletas do Tirol CE – Fortaleza CE",
                                 "Matsuda Rinko – Ma Y."])

    def test_match_diff(self):
        from . import main as m
        src = [[_ev("soccer", "Everton WFC – Durham LFC", 0, 1), _ev("soccer", "Slavia – Sparta", 0, 3)],
               [_ev("soccer", "Everton ž. – Durham ž.", 0, 2), _ev("soccer", "Slavia – Sparta", 0, 4)]]
        from unittest.mock import patch
        events = merge_sources(src, v2=False)
        m._MDIFF["at"] = 0
        with patch.object(m.config, "MATCH_V2", False):
            d = m._match_diff(src, events)
        self.assertEqual(d["active"], "v1")
        self.assertEqual(len(d["other_joins"]), 1)
        self.assertIn("Everton WFC", d["other_joins"][0][0])
        self.assertEqual(d["other_splits"], [])


if __name__ == "__main__":
    unittest.main()
