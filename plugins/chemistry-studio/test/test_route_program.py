"""Tests for the route-program toolkit. Run with the plugin runtime's interpreter:

    <venv>/bin/python3 -I plugins/chemistry-studio/test/test_route_program.py

Every expectation below is a canonical SMILES RDKit actually produced, not one read off a template
by eye: a curated SMARTS that is quietly wrong is the worst outcome this module can have, so each
one is pinned to its product here.

The handle tests are the ones that matter most. A mark is only useful if it survives a long run of
operations that do not touch it, and that is the property most likely to drift quietly, so it is
tested at depth rather than over one step.

The reversal of an index retro template is only exercised when ROUTE_PROGRAM_TEST_INDEX names a
directory holding one, because an index is local data that never ships with the repository.
"""

import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "python"))

from rdkit import Chem

import reactions_worker
import route_program


def apply(**payload):
    return route_program.handle({"op": "apply", **payload})


def named(transform_id, molecule, reagents=(), **extra):
    return apply(molecule=molecule, operation={"kind": "named", "id": transform_id},
                 reagents=list(reagents), **extra)


# One substrate and the whole expected answer per curated transformation.
CURATED = {
    "ester-hydrolysis": ("CCOC(=O)c1ccccc1", [], "O=C(O)c1ccccc1", ["CCO"]),
    "ester-formation": ("OC(=O)c1ccccc1", ["CCO"], "CCOC(=O)c1ccccc1", ["O"]),
    "amide-formation": ("OC(=O)c1ccccc1", ["CNC"], "CN(C)C(=O)c1ccccc1", ["O"]),
    "amide-hydrolysis": ("CNC(=O)c1ccccc1", [], "O=C(O)c1ccccc1", ["CN"]),
    "nhs-amide-coupling": ("CCN", ["CC(=O)ON1C(=O)CCC1=O"], "CCNC(C)=O",
                           ["O=C1CCC(=O)N1O"]),
    "maleimide-thiol-conjugation": ("CCS", ["CN1C(=O)C=CC1=O"], "CCSC1CC(=O)N(C)C1=O", []),
    "azide-alkyne-click": ("c1ccccc1C#C", ["c1ccccc1CN=[N+]=[N-]"],
                            "c1ccc(Cn2cc(-c3ccccc3)nn2)cc1", []),
    "azide-alkyne-click-reverse": ("c1ccccc1CN=[N+]=[N-]", ["c1ccccc1C#C"],
                                    "c1ccc(Cn2cc(-c3ccccc3)nn2)cc1", []),
    "n-acylation": ("Nc1ccccc1", ["CC(=O)Cl"], "CC(=O)Nc1ccccc1", ["Cl"]),
    "ketone-reduction": ("CC(=O)c1ccccc1", [], "CC(O)c1ccccc1", []),
    "aldehyde-reduction": ("O=Cc1ccccc1", [], "OCc1ccccc1", []),
    "secondary-alcohol-oxidation": ("CC(O)c1ccccc1", [], "CC(=O)c1ccccc1", []),
    "primary-alcohol-oxidation": ("OCc1ccccc1", [], "O=Cc1ccccc1", []),
    "aldehyde-oxidation": ("O=Cc1ccccc1", [], "O=C(O)c1ccccc1", []),
    # Two waters, because the oxygens have to go somewhere. Until 2026-10-14 this read `[]`
    # and the entry supplied no hydrogen, so the equation was short by 3 H2 and 2 O and could
    # never balance — every reduction in the curated set had the same fault, which meant a
    # route program using one always failed the audit.
    "nitro-reduction": ("O=[N+]([O-])c1ccccc1", [], "Nc1ccccc1", ["O", "O"]),
    "nitrile-hydrolysis": ("N#Cc1ccccc1", [], "O=C(O)c1ccccc1", ["N"]),
    "alkene-hydrogenation": ("C=Cc1ccccc1", [], "CCc1ccccc1", []),
    "halide-amination": ("BrCc1ccccc1", ["CNC"], "CN(C)Cc1ccccc1", ["Br"]),
    "phenol-alkylation": ("Oc1ccccc1", ["CI"], "COc1ccccc1", ["I"]),
    "acid-to-acyl-chloride": ("OC(=O)c1ccccc1", [], "O=C(Cl)c1ccccc1", []),
    # Protecting-group chemistry, added 2026-10-14. Until then the curated set held no
    # deprotection at all, so a peptide program had to reach for `amide-hydrolysis` with a
    # descriptive site phrase and died on the vocabulary: measured on chainP-2 and chainP-4,
    # both well-formed programs, both unbuildable. `n-carbamoylation` is here for the same
    # reason from the other side — `n-acylation` wants an acyl chloride and rejects benzyl
    # chloroformate, which is the standard way to put a Cbz on, so protection was unsayable too.
    #
    # Each of the five removals declares `carries: 1`, the map number that rides on the chain.
    # Size cannot stand in for it: Boc leaves isobutylene at 4 heavy atoms, which is smaller
    # than alanine's 6, while Fmoc leaves dibenzofulvene at 14 and Cbz leaves toluene at 7,
    # which are larger. A largest-fragment rule gets two of these three backwards, and the
    # default most-inherited-atoms rule returns the carbon dioxide.
    "fmoc-removal": ("C[C@H](NC(=O)OCC1c2ccccc2-c2ccccc21)C(=O)O", [], "C[C@H](N)C(=O)O",
                     ["C=C1c2ccccc2-c2ccccc21", "O=C=O"]),
    "boc-removal": ("C[C@H](NC(=O)OC(C)(C)C)C(=O)O", [], "C[C@H](N)C(=O)O", ["C=C(C)C", "O=C=O"]),
    # A second Boc rule, for the same reason trityl needs three: the freed atom differs. An
    # aromatic ring nitrogen must be written [nH:1] on the product side or it cannot be kekulised,
    # and `boc-removal`'s site is an aliphatic [NX3], which cannot match an aromatic `n` at all.
    #
    # It was MISSING, and the gap had teeth: the package ships Fmoc-Trp(Boc)-OH as the remedy for
    # the free-indole cleavage hazard, and nothing could take that Boc off again — so a route that
    # took the remedy could not express its own final deprotection. Example here is 1-Boc-indole.
    "ring-nitrogen-boc-removal": ("CC(C)(C)OC(=O)n1ccc2ccccc21", [], "c1ccc2[nH]ccc2c1",
                                  ["C=C(C)C", "O=C=O"]),
    "cbz-removal": ("C[C@H](NC(=O)OCc1ccccc1)C(=O)O", [], "C[C@H](N)C(=O)O", ["Cc1ccccc1", "O=C=O"]),
    "benzyl-ester-hydrogenolysis": ("C[C@H](N)C(=O)OCc1ccccc1", [], "C[C@H](N)C(=O)O", ["Cc1ccccc1"]),
    "tert-butyl-ester-removal": ("C[C@H](N)C(=O)OC(C)(C)C", [], "C[C@H](N)C(=O)O", ["C=C(C)C"]),
    # The hindered twin of the above, added 2026-10-15 so the aspartimide advice in compat_tables
    # names a side-chain ester the toolkit can actually carry. Its own rule rather than a widened
    # tert-butyl one: the two site phrases must stay disjoint, or a program that asks for the
    # bulky ester would silently strip a tert-butyl one instead.
    "mpe-ester-removal": ("C[C@H](N)C(=O)OC(C)(CC)CC", [], "C[C@H](N)C(=O)O", ["C=C(CC)CC"]),
    "n-carbamoylation": ("C[C@H](N)C(=O)O", ["ClC(=O)OCc1ccccc1"],
                         "C[C@H](NC(=O)OCc1ccccc1)C(=O)O", ["Cl"]),
    # Protection, added 2026-10-15. The set could REMOVE eleven groups and ADD only one, which is
    # fine for a peptide route — solid-phase synthesis buys its blocks protected — but blocks arm 2,
    # where the block is the thing being made. A protection is NOT the removal reversed: Fmoc comes
    # off as dibenzofulvene and CO2 under base but goes on from the chloroformate releasing HCl, and
    # trityl comes off with water giving triphenylmethanol. Only the tert-butyl ether is a true
    # reverse, isobutylene adding across the O-H, which is why it alone has no co-product.
    # Trityl chloride is the attested reagent: 68 templates over 2188 reactions in index-v10.
    # The dipeptide endgame, added 2026-10-15. A dipeptide BLOCK needs no new coupling verb — its
    # free acid couples exactly as a monomer's does — but the groups it carries must come off, or a
    # chain built from one can be assembled and never finished. The pseudoproline case is the one
    # worth reading: the oxazolidine is a cyclic N,O-acetal, so opening it restores BOTH the
    # side-chain hydroxyl and the backbone N-H and gives back the native serine, which is the whole
    # reason the kink is allowed to be temporary.
    "dmb-removal": ("CN(Cc1ccc(OC)cc1OC)C(=O)C[C@H](N)C(=O)O", ["O"],
                    "CNC(=O)C[C@H](N)C(=O)O", ["COc1ccc(CO)c(OC)c1"]),
    "pseudoproline-opening": ("C[C@H](N)C(=O)N1[C@@H](C(=O)O)COC1(C)C", ["O"],
                              "C[C@H](N)C(=O)N[C@H](CO)C(=O)O", ["CC(C)=O"]),
    "s-tritylation": ("N[C@@H](CS)C(=O)O", ["ClC(c1ccccc1)(c1ccccc1)c1ccccc1"],
                      "N[C@@H](CSC(c1ccccc1)(c1ccccc1)c1ccccc1)C(=O)O", ["Cl"]),
    "n-tritylation": ("N[C@@H](CC(=O)N)C(=O)O", ["ClC(c1ccccc1)(c1ccccc1)c1ccccc1"],
                      "N[C@@H](CC(=O)NC(c1ccccc1)(c1ccccc1)c1ccccc1)C(=O)O", ["Cl"]),
    "o-tert-butylation": ("COC(=O)[C@@H](CO)NC(=O)OC(C)(C)C", ["CC(C)=C"],
                          "COC(=O)[C@@H](COC(C)(C)C)NC(=O)OC(C)(C)C", []),
    # The remaining installers, added 2026-10-15. Each shipped removal had no counterpart, so a
    # route could take a group OFF and never put one ON. Probing the seven side-chain types the
    # 478-entry library needs showed phenol, alcohol, thiol, the Asn/Gln carboxamide and the
    # side-chain acid were already reachable (o-tert-butylation, s-tritylation, n-tritylation,
    # ester-formation with tBuOH); these four were not.
    #
    # Boc with the ANHYDRIDE, not the chloroformate: n-carbamoylation is written for Cl-CO-OR and
    # returns no-match on Boc2O, which is what is actually used — Boc-Cl is unstable. The leaving
    # tert-butyl carbonate is not isolable, so the equation ends at CO2 + tert-butanol.
    "boc-protection": ("NCCCC", ["CC(C)(C)OC(=O)OC(=O)OC(C)(C)C"],
                       "CCCCNC(=O)OC(C)(C)C", ["CC(C)(C)O", "O=C=O"]),
    # Only the TERMINAL NH2 of the guanidine. A pattern accepting any guanidine N-H matches two
    # nitrogens and the executor correctly refuses with ambiguous-site; the delta-NH carries the
    # side chain and is not where Pbf goes.
    "pbf-sulfonylation": ("NC(=N)NCCC", ["Cc1c(C)c2c(c(C)c1S(=O)(=O)Cl)CC(C)(C)O2"],
                          "CCCNC(=N)NS(=O)(=O)c1c(C)c(C)c2c(c1C)CC(C)(C)O2", ["Cl"]),
    # [nH] on the reactant side and [n] on the product: an aromatic nitrogen cannot be recounted
    # the way an aliphatic one can, which is the same asymmetry imidazole-trityl-removal needed.
    "imidazole-tritylation": ("c1cnc[nH]1", ["ClC(c1ccccc1)(c1ccccc1)c1ccccc1"],
                              "c1ccc(C(c2ccccc2)(c2ccccc2)n2ccnc2)cc1", ["Cl"]),
    # Dmb arrives by reductive amination on the amine BEFORE the residues are joined - it is not
    # installed onto an assembled chain - so the equation needs the aldehyde and a hydrogen.
    "dmb-installation": ("CNCC(=O)O", ["COc1ccc(C=O)c(OC)c1", "[H][H]"],
                         "COc1ccc(CN(C)CC(=O)O)c(OC)c1", ["O"]),
    # Peptide coupling in the C-to-N direction, added 2026-10-14. `amide-formation` carries the
    # ACID, and a curated verb can only occupy reactant slot 0 (see the `flexible` test below), so
    # a growing chain whose free end is the AMINE had no verb at all — which is the direction
    # solid-phase synthesis actually runs. Measured on chainP-6: a correct Fmoc hexapeptide died at
    # line 3 because the carried benzyl ester has no free carboxyl for `amide-formation` to use.
    "n-peptide-coupling": ("Nc1ccccc1", ["OC(=O)c1ccccc1"], "O=C(Nc1ccccc1)c1ccccc1", ["O"]),
    # The SPPS endgame, added 2026-10-15. Until these existed a program could assemble a fully
    # protected chain on the support and had no way to finish it: no side-chain removal for trityl,
    # tert-butyl ether or Pbf, and no cleavage from the support at all. Each releases what the acid
    # actually carries away, so the equation balances: triphenylmethanol from a trityl, isobutylene
    # from a tert-butyl ether, the sulfonic acid from Pbf.
    #
    # Trityl is three rules rather than one because the freed atom differs: a thiol and an
    # aliphatic nitrogen let the toolkit recount their hydrogens, but an imidazole ring nitrogen
    # must be written [nH:1] or the product cannot be kekulised. `trityl-removal` is the family
    # that picks between them, and it is in FAMILIES below.
    "s-trityl-removal": ("N[C@@H](CSC(c1ccccc1)(c1ccccc1)c1ccccc1)C(=O)O", ["O"], "N[C@@H](CS)C(=O)O",
                         ["OC(c1ccccc1)(c1ccccc1)c1ccccc1"]),
    "se-trityl-removal": ("C[Se]C(c1ccccc1)(c1ccccc1)c1ccccc1", ["O"], "C[SeH]",
                          ["OC(c1ccccc1)(c1ccccc1)c1ccccc1"]),
    "n-trityl-removal": ("O=C(NC(c1ccccc1)(c1ccccc1)c1ccccc1)C[C@H](N)C(=O)O", ["O"],
                         "NC(=O)C[C@H](N)C(=O)O", ["OC(c1ccccc1)(c1ccccc1)c1ccccc1"]),
    "imidazole-trityl-removal": ("N[C@@H](Cc1cn(C(c2ccccc2)(c2ccccc2)c2ccccc2)cn1)C(=O)O", ["O"],
                                 "N[C@@H](Cc1c[nH]cn1)C(=O)O", ["OC(c1ccccc1)(c1ccccc1)c1ccccc1"]),
    "tert-butyl-ether-removal": ("N[C@@H](COC(C)(C)C)C(=O)O", [], "N[C@@H](CO)C(=O)O", ["C=C(C)C"]),
    "pbf-removal": ("N[C@@H](CCCN=C(N)NS(=O)(=O)c1c(C)c(C)c2c(c1C)CC(C)(C)O2)C(=O)O", ["O"],
                    "NC(N)=NCCC[C@H](N)C(=O)O", ["Cc1c(C)c(S(=O)(=O)O)c(C)c2c1OC(C)(C)C2"]),
    # The chain is the PEPTIDE, not the support. This entry asserted the reverse until 2026-10-15,
    # and the suite passed the whole time: `carries` was 1, which is `[#0:1]`, the resin dummy atom,
    # so the last step of every solid-phase route handed back `*O` and returned the peptide as a
    # co-product. Caught by assembling a hexapeptide from non-natural blocks and reading what came
    # out of the cleavage. `carries` is now 2, the ester oxygen that stays with the acid.
    "resin-cleavage": ("*OC(=O)[C@@H](C)N", ["O"], "C[C@@H](N)C(=O)O", ["*O"]),
    # The AMIDE release, added 2026-10-18 for the Rink-type linker. Water is consumed: the
    # support-nitrogen bond is broken, the support leaves as its alcohol and the peptide retains
    # the C-terminal carboxamide. `carries` is 3, the carbonyl carbon, because the peptide is the
    # fragment that continues the route. Without the water the equation is one H short, which the
    # generated amide route found at its final statement on 2026-10-18.
    "resin-cleavage-amide": ("*NC(=O)[C@@H](C)N", ["O"], "C[C@@H](N)C(N)=O", ["*O"]),
    # Formylation: formic acid has no carbon substituent on the carbonyl, so the generic amide
    # transform cannot take it. This rule is why the N-terminal formyl group works.
    "n-formylation": ("NCC(=O)O", ["O=CO"], "O=CNCC(=O)O", ["O"]),
    # The C-terminal ester and hydrazide releases. Both break the same support ester as
    # `resin-cleavage`, but the nucleophile decides the product.
    "resin-ester-cleavage": ("*OC(=O)[C@@H](C)N", ["CO"], "COC(=O)[C@@H](C)N", ["*O"]),
    "resin-hydrazide-cleavage": ("*OC(=O)[C@@H](C)N", ["NN"], "C[C@@H](N)C(=O)NN", ["*O"]),
    # The third HMBA-type nucleophile: hydroxylamine gives the C-terminal hydroxamate.
    "resin-hydroxamate-cleavage": ("*OC(=O)[C@@H](C)N", ["NO"], "C[C@@H](N)C(=O)NO", ["*O"]),
    # Orthogonal Cys deprotections: Acm by the formal Hg(II)/water route, StBu by thiol exchange.
    "acm-removal-hg": ("N[C@@H](CSCNC(=O)C)C(=O)O", ["O"], "N[C@@H](CS)C(=O)O", ["CC(=O)NCO"]),
    "stbu-removal": ("CC(C)(C)SSC[C@H](N)C(=O)O", ["CS"], "N[C@@H](CS)C(=O)O",
                     ["CSSC(C)(C)C"]),
    # Orthogonal side-chain deprotections. Dde and Ddiv share one enamine rule; hydrazine displaces
    # the amine and carries the enamine away as its hydrazone. Alloc and the allyl ester are the
    # Pd(0)-labile pair; the equation is the formal hydrolysis, so the allyl fragment leaves as
    # allyl alcohol rather than the nucleophile adduct the practical route traps.
    "dde-removal": ("CC(=C1C(=O)CC(C)(C)CC1=O)NC", ["NN"], "CN",
                    ["CC(=NN)C1C(=O)CC(C)(C)CC1=O"]),
    "hydrazide-thioesterification": ("CC(=O)NN", ["CCS"], "CCSC(C)=O", ["NN"]),
    "native-chemical-ligation": ("CC(=O)SCC", ["N[C@@H](CS)C(=O)N"],
                                  "CC(=O)N[C@@H](CS)C(N)=O", ["CCS"]),
    "cys-desulfurization": ("N[C@@H](CS)C(=O)O", ["CCS"],
                             "C[C@H](N)C(=O)O", ["CC=S", "S"]),
    "alloc-protection": ("CCN", ["C=CCOC(=O)ON1C(=O)CCC1=O"], "C=CCOC(=O)NCC",
                          ["O=C1CCC(=O)N1O"]),
    "alloc-removal": ("C=CCOC(=O)NCC", ["O"], "CCN", ["C=CCO", "O=C=O"]),
    "allyl-ester-removal": ("C=CCOC(=O)C", ["O"], "CC(=O)O", ["C=CCO"]),
    "otmse-removal": ("C[Si](C)(C)CCOC(=O)C", ["O"], "CC(=O)O", ["C=C", "C[Si](C)(C)O"]),
    "odmab-removal": ("CC(=O)OCC1=CC=C(NC(=C2C(=O)CC(C)(C)CC2=O)CC(C)C)C=C1", ["NN", "O"],
                      "CC(=O)O", ["CC(C)CC(=NN)C1C(=O)CC(C)(C)CC1=O", "Nc1ccc(CO)cc1"]),
    "c-terminal-aldehyde-ozonolysis": ("*NC(=O)C=CC(NC(=O)C)", ["[O]O[O]", "CSC"],
                                       "CC(=O)NCC=O", ["*NC(=O)C=O", "CS(C)=O"]),
}

# One substrate and the whole expected answer per curated closure: two sites on one molecule.
CLOSURES = ("disulfide-closure", "bis-halomethyl-bridge", "mdbx-staple-ortho",
            "mdbx-staple-para", "head-to-tail-macrolactamisation",
            "sidechain-macrolactamisation")

# A family verb names the intent and dispatches to the member that fits the molecule, so it has no
# SMARTS, no single site, and no one product to claim -- the member it picks has all three. Listed
# apart from CURATED for exactly that reason; FamilyVerbs below covers what it does instead.
FAMILIES = ("n-deprotect", "trityl-removal")

KETONE_REDUCTION_SMARTS = "[#6:1][C:2](=[O:3])[#6:4]>>[#6:1][CH1:2]([OH:3])[#6:4]"
HYDROGENATION_SMARTS = "[CX3:1]=[CX3:2]>>[C:1][C:2]"


class CuratedSet(unittest.TestCase):
    def test_every_curated_transformation_is_listed_with_a_site(self):
        listed = route_program.handle({"op": "transforms"})
        self.assertTrue(listed["ok"])
        ids = [t["id"] for t in listed["transforms"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(CURATED) | set(CLOSURES) | set(FAMILIES))
        for entry in listed["transforms"]:
            self.assertEqual(sorted(entry), ["id", "site", "siteSlots", "summary"])
            self.assertTrue(entry["summary"].endswith("."), entry)
            if entry["id"] in FAMILIES:
                # It declares no site: which group it acts on depends on the molecule in hand.
                self.assertIsNone(entry["site"])
                self.assertEqual(entry["siteSlots"], [])
                self.assertTrue(route_program._tables()["byId"][entry["id"]]["family"])
            elif entry["id"] in CLOSURES:
                # A closure declares the two sites it joins and no single site of its own.
                self.assertIsNone(entry["site"])
                self.assertEqual(len(entry["siteSlots"]), 2)
                for phrase in entry["siteSlots"]:
                    self.assertIn(phrase, route_program._tables()["sites"])
            else:
                self.assertEqual(entry["siteSlots"], [])
                self.assertIn(entry["site"], route_program._tables()["sites"])

    def test_every_curated_transformation_gives_the_product_it_claims(self):
        for transform_id, (molecule, reagents, product, co_products) in sorted(CURATED.items()):
            with self.subTest(transform_id):
                out = named(transform_id, molecule, reagents)
                self.assertTrue(out.get("ok"), out)
                self.assertEqual(out["product"], product)
                self.assertEqual(out["coProducts"], co_products)
                self.assertEqual(out["site"]["phrase"], route_program._tables()["byId"][transform_id]["site"])
                self.assertTrue(out["site"]["atoms"])

    def test_ddiv_uses_the_same_enamine_rule_as_dde(self):
        out = named("dde-removal", "CC(C)CC(=C1C(=O)CC(C)(C)CC1=O)NC", ["NN"])
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["product"], "CN")
        self.assertEqual(out["coProducts"], ["CC(C)CC(=NN)C1C(=O)CC(C)(C)CC1=O"])

    def test_the_support_amide_release_consumes_the_water_it_needs(self):
        out = named("resin-cleavage-amide", "*NC(=O)[C@@H](C)N", ["O"])
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["coReactants"], ["O"])
        self.assertEqual(out["coProducts"], ["*O"])
        self.assertEqual(out["product"], "C[C@@H](N)C(N)=O")

    def test_the_formula_is_the_main_product_s(self):
        self.assertEqual(named("nitro-reduction", "O=[N+]([O-])c1ccccc1")["formula"], "C6H7N")
        self.assertEqual(named("ester-hydrolysis", "CCOC(=O)c1ccccc1")["formula"], "C7H6O2")

    def test_a_co_product_is_returned_apart_from_the_carried_one(self):
        # The acyl part is the smaller fragment here, so a largest-fragment rule would hand back the
        # alcohol: what is carried is the fragment made of the atoms that came in.
        out = named("ester-hydrolysis", "CC(=O)OCCCCCCCCCCCC")
        self.assertEqual(out["product"], "CC(=O)O")
        self.assertEqual(out["coProducts"], ["CCCCCCCCCCCCO"])

    def test_a_routine_reagent_need_not_be_named_and_a_substantive_one_must_be(self):
        self.assertTrue(named("ester-hydrolysis", "CCOC(=O)c1ccccc1").get("ok"))
        self.assertTrue(named("ester-hydrolysis", "CCOC(=O)c1ccccc1", ["O"]).get("ok"))
        missing = named("ester-formation", "OC(=O)c1ccccc1")
        self.assertEqual(missing["error"], "no-match")
        self.assertIn("alcohol", missing["message"])

    def test_a_multi_reagent_pattern_says_how_many_it_needs_and_how_many_it_got(self):
        """A self-authored SMARTS may take more than one reagent, and the refusal has to say so.

        The message was "This transformation needs a reagent and none was given" for every unfilled
        slot: singular, and silent about the arity, so a three-component pattern given ONE reagent
        was refused in the same words as one given none. Measured on the malonic ester synthesis,
        whose alkylation is exactly that pattern — the pattern was right and the fix rounds went on
        re-guessing it.
        """
        # malonate + hydroxide + alkyl halide: three reactant templates, so two reagents.
        alkylation = ("[CX4;H2:1]([CX3:2](=[OX1:3])[OX2:4][CX4:5])[CX3:6](=[OX1:7])[OX2:8][CX4:9]"
                      ".[OH1-:10].[CX4:11][Cl,Br,I:12]"
                      ">>[CX4;H1:1]([CX3:2](=[OX1:3])[OX2:4][CX4:5])([CX3:6](=[OX1:7])[OX2:8][CX4:9])"
                      "[CX4:11].[OH2:10].[Cl,Br,I-:12]")

        def apply_with(reagents):
            return apply(molecule="CCOC(=O)CC(=O)OCC", reagents=reagents,
                         operation={"kind": "smarts", "smarts": alkylation})

        none_given = apply_with([])
        self.assertEqual(none_given["error"], "no-match")
        self.assertIn("plus 2 reagents", none_given["message"])
        self.assertIn("0 were given", none_given["message"])

        one_given = apply_with(["[OH-]"])
        self.assertEqual(one_given["error"], "no-match")
        self.assertIn("1 was given", one_given["message"])
        self.assertIn("position 2", one_given["message"])
        # The two cases must not read alike; that sameness is the defect.
        self.assertNotEqual(none_given["message"], one_given["message"])

    def test_an_explicit_hydrogen_in_a_self_authored_pattern_is_named_as_the_fault(self):
        """The malonic ester synthesis spent all six of its turns on this, 2026-11-06.

        Its decarboxylation pattern ended `[CX3:10](=[OX1:11])[OX2:12][H:13]`. A carboxylic acid's
        hydrogen is implicit in the graph, so the template matched nothing — and the refusal said
        "does not apply to the carried molecule" and offered a curated alternative, both true and
        both pointing at the molecule, which was never wrong. `[OX2H1:12]` in place of those two
        atoms makes the same pattern run.
        """
        mol = "CCOC(=O)C(C)(CC)C(=O)O"
        tail = "[CX3:10](=[OX1:11])"
        head = "[CH3:1][C:2]([CH2:3][CH3:4])([CX3:5](=[OX1:6])[OX2:7][CH2:8][CH3:9])"
        product = "[CH3:1][CH:2]([CH2:3][CH3:4])[CX3:5](=[OX1:6])[OX2:7][CH2:8][CH3:9].[O:12]=[C:10]=[O:11]"
        with_h = apply(molecule=mol, operation={"kind": "smarts", "smarts": f"{head}{tail}[OX2:12][H:13]>>{product}"})
        self.assertEqual(with_h["error"], "no-match")
        self.assertIn("explicit hydrogen atom", with_h["message"])
        self.assertIn("about the pattern, not the molecule", with_h["message"])

        # The same pattern with the count inside the atom runs, which is what the note tells them.
        fixed = apply(molecule=mol, operation={"kind": "smarts", "smarts": f"{head}{tail}[OX2H1:12]>>{product}"})
        self.assertTrue(fixed.get("ok"), fixed.get("message"))
        self.assertEqual(fixed["product"], "CCOC(=O)C(C)CC")

    def test_atom_map_preserves_a_radical(self):
        for marked in (False, True):
            with self.subTest(marked=marked):
                mol, marks = route_program._read("[CH3:903]", marked)
                self.assertEqual(mol.GetAtomWithIdx(0).GetNumRadicalElectrons(), 1)
                self.assertEqual(mol.GetAtomWithIdx(0).GetTotalNumHs(), 3)
                self.assertEqual(marks, {0: 903} if marked else {})

    def test_a_mark_does_not_change_what_a_pattern_does(self):
        """Provenance must not change chemistry, and for one class of pattern it did.

        A marked atom is serialised as a bracket atom — `[OH:903]`, `[CH3:901]` — purely because it
        carries a map number, and a bracket atom's hydrogens are EXPLICIT. The malonic ester's
        decarboxylation maps the acid's OH oxygen into the CO2 byproduct: written plainly the
        hydrogen is implicit and RDKit drops it, giving `O=C=O`, but carried on `[OH:903]` the
        hydrogen travels and gives `O=C=[OH]`, which fails sanitisation at valence 3. The outcome
        was discarded and the step reported as "does not apply to the carried molecule" — so the
        same pattern worked at step 1 and failed at step 4, invisibly. Measured 2026-11-06 after
        that route spent all six of its turns on it, twice.
        """
        decarboxylate = ("[OX2H1:1][CX3:2](=[OX1:3])[C:4][CX3:5](=[OX1:6])[OX2H1:7]"
                         ">>[OX2H1:1][CX3:2](=[OX1:3])[CH1:4].[C:5](=[O:6])=[O:7]")
        operation = {"kind": "smarts", "smarts": decarboxylate}
        plain = "CCC(C)(C(=O)O)C(=O)O"
        # The same molecule as a HANDLE, with marks on the atoms an earlier step touched, which is
        # exactly what the application carries from line to line.
        handle = "C[CH2:902][C:902]([CH3:901])([C:903](=O)[OH:903])[C:903](=O)[OH:903]"

        clean = apply(molecule=plain, operation=operation)
        marked = apply(moleculeHandle=handle, operation=operation, markAs=904)
        for label, out in (("plain", clean), ("marked", marked)):
            with self.subTest(label):
                self.assertTrue(out.get("ok"), f"{label}: {out.get('message')}")
                self.assertEqual(out["product"], "CCC(C)C(=O)O")
                self.assertEqual(out["coProducts"], ["O=C=O"], "the hydrogen must not ride into the CO2")

    def test_the_hydrogen_note_is_silent_where_it_would_mislead(self):
        # An H COUNT is the correct idiom and carries no explicit atom, so a pattern using one must
        # never be accused of this; and a CURATED pattern is the package's to fix, so telling the
        # author about it would be advice they cannot act on.
        counts = apply(molecule="CC(=O)O", reagents=["CI"], operation={"kind": "smarts", "smarts":
                       "[CX4;H2:1]([CX3:2]=[OX1:3])[CX3:4]=[OX1:5].[CH3:6][I:7]"
                       ">>[CX4:1]([CH3:6])([CX3:2]=[OX1:3])[CX3:4]=[OX1:5].[I:7][H]"})
        self.assertNotIn("explicit hydrogen", counts.get("message", ""))
        curated = named("ester-hydrolysis", "c1ccccc1")
        self.assertNotIn("explicit hydrogen", curated.get("message", ""))

    def test_a_role_beginning_with_a_vowel_reads_as_an(self):
        # "needs a amine" was in every such refusal, including the one a model is asked to act on.
        self.assertIn("needs an amine", named("amide-formation", "CC(=O)O")["message"])


class ProtectingGroups(unittest.TestCase):
    """Which fragment continues the route when a step cuts the molecule in two.

    The toolkit cannot read this off the chemistry: both sides of an ester hydrolysis are made of
    the atoms that went in, and the route is the only thing that knows which one it is following.
    So a curated transformation that cleaves declares the map number riding on the chain
    (`carries`), and a caller may override with `carry`. Everything here is a case where getting it
    wrong is silent — the step succeeds, the wrong molecule goes forward, and the route fails
    several lines later on something that is not the mistake."""

    FMOC_LYS_BOC = "O=C(O)[C@H](CCCCNC(=O)OC(C)(C)C)NC(=O)OCC1c2ccccc2-c2ccccc21"

    def test_a_deprotection_carries_the_chain_and_not_the_protecting_group(self):
        # The point of `carries`. Without it the default rule hands back carbon dioxide, which has
        # the most template-named atoms of any fragment here.
        for transform_id, substrate in (
            ("fmoc-removal", "C[C@H](NC(=O)OCC1c2ccccc2-c2ccccc21)C(=O)O"),
            ("boc-removal", "C[C@H](NC(=O)OC(C)(C)C)C(=O)O"),
            ("cbz-removal", "C[C@H](NC(=O)OCc1ccccc1)C(=O)O"),
        ):
            with self.subTest(transform_id):
                out = named(transform_id, substrate)
                self.assertTrue(out.get("ok"), out)
                self.assertEqual(out["product"], "C[C@H](N)C(=O)O")
                self.assertIn("O=C=O", out["coProducts"])

    def test_size_would_get_fmoc_and_cbz_backwards(self):
        # Why `carries` is a declaration and not a heuristic. Dibenzofulvene (14 heavy atoms) and
        # toluene (7) are both bigger than alanine (6); isobutylene (4) is smaller. Any rule that
        # reads size alone is wrong for two of these three.
        for transform_id, substrate, byproduct in (
            ("fmoc-removal", "C[C@H](NC(=O)OCC1c2ccccc2-c2ccccc21)C(=O)O", "C=C1c2ccccc2-c2ccccc21"),
            ("cbz-removal", "C[C@H](NC(=O)OCc1ccccc1)C(=O)O", "Cc1ccccc1"),
        ):
            with self.subTest(transform_id):
                out = named(transform_id, substrate)
                self.assertIn(byproduct, out["coProducts"])
                biggest = named(transform_id, substrate, carry="largest")
                self.assertEqual(biggest["product"], byproduct)

    def test_each_protecting_group_is_removed_without_touching_the_other(self):
        # Fmoc-Lys(Boc)-OH holds two carbamates. This is the selectivity a peptide route needs and
        # the reason the site vocabulary gained the precise phrases: `carbamate` cannot choose.
        fmoc_off = named("fmoc-removal", self.FMOC_LYS_BOC)
        self.assertEqual(fmoc_off["product"], "CC(C)(C)OC(=O)NCCCC[C@H](N)C(=O)O")
        boc_off = named("boc-removal", self.FMOC_LYS_BOC)
        self.assertEqual(boc_off["product"], "NCCCC[C@H](NC(=O)OCC1c2ccccc2-c2ccccc21)C(=O)O")
        loose = named("fmoc-removal", self.FMOC_LYS_BOC, site="carbamate")
        self.assertEqual(loose["error"], "ambiguous-site")

    def test_the_stereocentre_survives_a_deprotection(self):
        # The alpha carbon is untouched by every one of these, so an inverted product would mean
        # the SMARTS is reordering branches around it.
        for transform_id, substrate in (
            ("fmoc-removal", "C[C@H](NC(=O)OCC1c2ccccc2-c2ccccc21)C(=O)O"),
            ("boc-removal", "C[C@H](NC(=O)OC(C)(C)C)C(=O)O"),
            ("tert-butyl-ester-removal", "C[C@H](N)C(=O)OC(C)(C)C"),
        ):
            with self.subTest(transform_id):
                self.assertEqual(named(transform_id, substrate)["product"], "C[C@H](N)C(=O)O")

    def test_carry_names_a_fragment_outright(self):
        # TFA-Gly-OMe, one amide, so the site is unambiguous and only the fragment choice is in
        # question. `amide-hydrolysis` declares no `carries`: either side of an amide can be the
        # chain, which is exactly when the caller has to say.
        tfa_gly_ome, peptide, tfa = "COC(=O)CNC(=O)C(F)(F)F", "COC(=O)CN", "O=C(O)C(F)(F)F"
        default = named("amide-hydrolysis", tfa_gly_ome, site="amide")
        self.assertEqual(default["product"], tfa)
        # And `largest` is no help here either: trifluoroacetic acid has 7 heavy atoms against the
        # glycine ester's 6. Naming the fragment is the only reliable way to say it.
        self.assertEqual(named("amide-hydrolysis", tfa_gly_ome, site="amide",
                               carry="largest")["product"], tfa)
        out = named("amide-hydrolysis", tfa_gly_ome, site="amide", carry=peptide)
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["product"], peptide)
        self.assertEqual(out["coProducts"], [tfa])

    def test_a_carry_the_step_cannot_form_is_an_error_and_lists_what_it_does_form(self):
        # The value of saying it outright: a line that misunderstands its own reaction is caught
        # here rather than three steps downstream.
        out = named("boc-removal", "C[C@H](NC(=O)OC(C)(C)C)C(=O)O", carry="c1ccccc1")
        self.assertEqual(out["error"], "no-match")
        self.assertIn("C[C@H](N)C(=O)O", out["message"])
        self.assertEqual(named("boc-removal", "C[C@H](NC(=O)OC(C)(C)C)C(=O)O",
                               carry={"kind": "banana"})["error"], "unparsable")

    def test_protection_accepts_a_chloroformate(self):
        # The chainP-4 block: Cbz-Cl is a chloroformate, so `n-acylation` rejects it.
        self.assertEqual(named("n-acylation", "C[C@H](N)C(=O)O", ["ClC(=O)OCc1ccccc1"])["error"],
                         "no-match")
        out = named("n-carbamoylation", "C[C@H](N)C(=O)O", ["ClC(=O)OCc1ccccc1"])
        self.assertEqual(out["product"], "C[C@H](NC(=O)OCc1ccccc1)C(=O)O")

    def test_a_dipeptide_route_runs_end_to_end(self):
        # chainP-2's target, which program mode could not build at all before this.
        coupled = named("amide-formation", "CC(C)(C)OC(=O)NCC(=O)O", ["COC(=O)[C@H](C)N"])
        self.assertEqual(coupled["product"], "COC(=O)[C@H](C)NC(=O)CNC(=O)OC(C)(C)C")
        freed = named("boc-removal", coupled["product"])
        self.assertEqual(freed["product"], "COC(=O)[C@H](C)NC(=O)CN")


class WhichVerbsApply(unittest.TestCase):
    """Step two of the three-part recipe: name the class, CHECK IT AGAINST THE LIBRARY, implement.

    Steps one and three were already here — `named=` is the class and the engine derives the
    product, so a mass-balance error is impossible by construction — and nothing checked the
    middle. A verb that cannot act on the carried molecule was discovered only by failing, and the
    refusal named what was missing rather than what would have worked.

    Measured 2026-10-14 on chainP-6: a correct Fmoc solution-phase hexapeptide, five `fmoc-removal`
    steps and a final hydrogenolysis, died at line 3 on `amide-formation` applied to a benzyl ester.
    The message said "The carried molecule has no carboxylic acid", which is true and useless: the
    chain was the amine, and the verb for that direction is `n-peptide-coupling`."""

    PHE_OBN = "O=C(OCc1ccccc1)[C@H](Cc1ccccc1)N"   # H-Phe-OBn: free amine, carboxyl esterified
    FMOC_LEU = "O=C(OCC1c2ccccc2-c2ccccc21)N[C@@H](CC(C)C)C(=O)O"

    def test_a_wrong_verb_is_told_which_verb_does_apply(self):
        out = named("amide-formation", self.PHE_OBN, [self.FMOC_LEU])
        self.assertEqual(out["error"], "absent-site")
        self.assertIn("no carboxylic acid", out["message"])
        self.assertIn("n-peptide-coupling", out["message"])

    def test_the_verb_it_names_actually_works(self):
        # The point of naming it: following the advice has to succeed, or the advice is the
        # chainL-3 pattern — correct, and pointing at something the reader cannot do.
        out = named("n-peptide-coupling", self.PHE_OBN, [self.FMOC_LEU])
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["product"],
                         "CC(C)C[C@H](NC(=O)OCC1c2ccccc2-c2ccccc21)C(=O)N[C@@H](Cc1ccccc1)C(=O)OCc1ccccc1")
        self.assertEqual(out["coProducts"], ["O"])
        # Both centres stay L, and the product writes them with OPPOSITE tags — `[C@H]` for the
        # leucine, `[C@@H]` for the phenylalanine — because the atom order differs. That is why the
        # configuration is asserted with a CIP labeller and never by comparing the @/@@ tag.
        from rdkit import Chem
        from rdkit.Chem import rdCIPLabeler
        mol = Chem.MolFromSmiles(out["product"])
        rdCIPLabeler.AssignCIPLabels(mol)
        labels = sorted(a.GetPropsAsDict()["_CIPCode"] for a in mol.GetAtoms() if a.HasProp("_CIPCode"))
        self.assertEqual(labels, ["S", "S"], "both amino acids must remain L through the coupling")

    def test_the_two_coupling_directions_are_separate_verbs(self):
        # A curated verb only ever occupies reactant slot 0, so the carried molecule decides which
        # verb applies. Carrying the acid is amide-formation; carrying the amine is the new one.
        acid, amine = "CC(C)(C)OC(=O)NCC(=O)O", "COC(=O)[C@H](C)N"
        self.assertTrue(named("amide-formation", acid, [amine]).get("ok"))
        self.assertEqual(named("n-peptide-coupling", acid, [amine])["error"], "absent-site")
        self.assertTrue(named("n-peptide-coupling", amine, [acid]).get("ok"))
        self.assertEqual(named("amide-formation", amine, [acid])["error"], "absent-site")

    def test_nothing_is_offered_when_nothing_applies(self):
        # Methane with no reagents: the clause is absent rather than empty, so a failure stays one
        # sentence when there is no help to give.
        out = named("amide-formation", "C")
        self.assertNotIn("DO apply", out["message"])

    def test_the_advice_respects_the_reagents_actually_given(self):
        # A verb is only offered when it fires with what the line has. Without the acid partner,
        # n-peptide-coupling cannot run, so it must not be suggested.
        out = named("amide-formation", self.PHE_OBN)
        self.assertNotIn("n-peptide-coupling", out.get("message", ""))


class SiteResolution(unittest.TestCase):
    def test_exactly_one_match_is_applied_and_its_atoms_reported(self):
        out = named("ketone-reduction", "CCCC(=O)C")
        self.assertEqual(out["product"], "CCCC(C)O")
        self.assertEqual(out["site"], {"phrase": "ketone", "atoms": [2, 3, 4, 5]})

    def test_no_match_at_all_is_absent_site(self):
        out = named("ketone-reduction", "CCOC(=O)c1ccccc1")
        self.assertEqual(out["error"], "absent-site")
        self.assertIn("no ketone", out["message"])

    def test_several_matches_are_ambiguous_and_never_guessed(self):
        out = named("ester-hydrolysis", "CCOC(=O)c1ccc(C(=O)OCC)cc1")
        self.assertEqual(out["error"], "ambiguous-site")
        self.assertIn("2 places", out["message"])

    def test_a_symmetric_group_is_one_place_not_several(self):
        out = named("ketone-reduction", "CC(C)=O")
        self.assertEqual(out["product"], "CC(C)O")

    def test_a_caller_s_phrase_overrides_the_transformation_s_own(self):
        # Two esters, so the declared phrase cannot discriminate; a narrower phrase can.
        both = named("ester-hydrolysis", "CCOC(=O)COC(C)=O")
        self.assertEqual(both["error"], "ambiguous-site")
        narrowed = named("ester-hydrolysis", "CCOC(=O)COC(C)=O", site={"kind": "phrase", "phrase": "ether"})
        self.assertEqual(narrowed["error"], "absent-site")

    def test_a_bare_string_site_is_still_read_as_a_phrase(self):
        # The shape the first adapter sent, kept working so the two sides can land independently.
        out = named("ester-hydrolysis", "CCOC(=O)COC(C)=O", site="ether")
        self.assertEqual(out["error"], "absent-site")

    def test_a_site_that_resolves_but_cannot_react_is_no_match_not_a_guess(self):
        # "alkyl halide" covers C-F; the displacement does not, so the site resolves and the
        # transformation then declines rather than inventing a product.
        out = named("halide-amination", "FCc1ccccc1", ["CNC"])
        self.assertEqual(out["error"], "no-match")
        self.assertIn("alkyl halide", out["message"])

    def test_a_phrase_outside_the_vocabulary_is_an_unresolved_name(self):
        out = named("ketone-reduction", "CC(=O)C", site={"kind": "phrase", "phrase": "unicorn group"})
        self.assertEqual(out["error"], "unresolved-name")
        self.assertIn("unicorn group", out["message"])

    def test_an_operation_with_no_site_and_several_places_is_ambiguous(self):
        # Not a symmetric diketone: reducing either carbonyl of one of those gives the same
        # molecule, which is one place, not two.
        out = apply(molecule="CC(=O)CCCC(=O)CC",
                    operation={"kind": "smarts", "smarts": KETONE_REDUCTION_SMARTS})
        self.assertEqual(out["error"], "ambiguous-site")
        self.assertIn("no site was named", out["message"])

    def test_an_operation_with_no_site_and_one_place_is_fine(self):
        out = apply(molecule="CC(=O)c1ccccc1",
                    operation={"kind": "smarts", "smarts": KETONE_REDUCTION_SMARTS})
        self.assertEqual(out["product"], "CC(O)c1ccccc1")
        self.assertNotIn("site", out)


class Errors(unittest.TestCase):
    def test_an_unknown_curated_id_is_an_unresolved_name(self):
        out = named("no-such-transformation", "CC(=O)C")
        self.assertEqual(out["error"], "unresolved-name")

    def test_a_transformation_that_does_not_apply_is_no_match(self):
        out = apply(molecule="c1ccccc1", operation={"kind": "smarts", "smarts": KETONE_REDUCTION_SMARTS})
        self.assertEqual(out["error"], "no-match")

    def test_unreadable_input_is_unparsable(self):
        self.assertEqual(named("ketone-reduction", "not a smiles")["error"], "unparsable")
        self.assertEqual(apply(operation={"kind": "named", "id": "ketone-reduction"})["error"], "unparsable")
        self.assertEqual(apply(molecule="CC(=O)C", operation={"kind": "smarts", "smarts": "nonsense"})["error"], "unparsable")
        self.assertEqual(apply(molecule="CC(=O)C", operation={"kind": "wishful", "id": "x"})["error"], "unparsable")
        self.assertEqual(route_program.handle({"op": "levitate"})["error"], "unparsable")
        self.assertEqual(route_program.handle("not an object")["error"], "unparsable")
        self.assertEqual(named("ester-formation", "OC(=O)c1ccccc1", ["not a smiles"])["error"], "unparsable")

    def test_a_template_that_is_not_in_the_index_is_unknown(self):
        with tempfile.TemporaryDirectory() as empty:
            out = apply(molecule="CC(=O)C", operation={"kind": "template", "id": "whatever", "indexDir": empty})
            self.assertEqual(out["error"], "unknown-template")
        out = apply(molecule="CC(=O)C", operation={"kind": "template", "id": "whatever",
                                                   "indexDir": os.path.join(HERE, "no-such-index")})
        self.assertEqual(out["error"], "unknown-template")
        self.assertEqual(apply(molecule="CC(=O)C", operation={"kind": "template"})["error"], "unknown-template")

    def test_a_budget_too_small_to_answer_in_is_reported_rather_than_overrun(self):
        polyene = "C=C" + "CC=C" * 40
        out = apply(molecule=polyene, operation={"kind": "smarts", "smarts": HYDROGENATION_SMARTS},
                    budgetSeconds=0.001)
        self.assertEqual(out["error"], "budget", out)

    def test_a_generous_budget_is_clamped_rather_than_honoured(self):
        out = apply(molecule="CC(=O)c1ccccc1", operation={"kind": "named", "id": "ketone-reduction"},
                    budgetSeconds=10_000)
        self.assertTrue(out.get("ok"), out)


class Describe(unittest.TestCase):
    def test_describe_reports_the_formula_and_only_the_sites_that_are_present(self):
        out = route_program.handle({"op": "describe", "molecule": "CCOC(=O)c1ccc(O)cc1"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["formula"], "C9H10O3")
        self.assertIn("ester", out["sites"])
        self.assertIn("phenol", out["sites"])
        self.assertNotIn("ketone", out["sites"])
        self.assertNotIn("nitro group", out["sites"])
        self.assertTrue(out["summary"].startswith("C9H10O3, 12 heavy atoms;"), out["summary"])

    def test_aliphatic_amine_does_not_count_the_guanidine(self):
        # Ac-Arg-Lys-OH: the arginine guanidine is a "free amine" by the broad phrase, but it is
        # not an aliphatic amine and must not compete with the lysine NHS target.
        out = route_program.handle({
            "op": "describe",
            "molecule": "CC(=O)N[C@@H](CCCNC(N)=N)C(=O)N[C@@H](CCCCN)C(=O)O",
        })
        self.assertTrue(out["ok"])
        self.assertIn("guanidine", out["sites"])
        self.assertIn("aliphatic amine", out["sites"])
        self.assertIn("aliphatic amine", out["summary"])
        self.assertNotIn("aliphatic amine (", out["summary"])

    def test_describe_says_when_a_phrase_cannot_discriminate(self):
        out = route_program.handle({"op": "describe", "molecule": "CCOC(=O)c1ccc(C(=O)OCC)cc1"})
        self.assertIn("ester (2)", out["summary"])

    def test_describe_of_a_molecule_with_nothing_named_says_so(self):
        out = route_program.handle({"op": "describe", "molecule": "C1CCCCC1"})
        self.assertEqual(out["sites"], [])
        self.assertIn("no named site present", out["summary"])

    def test_describe_needs_a_readable_molecule(self):
        self.assertEqual(route_program.handle({"op": "describe", "molecule": "???"})["error"], "unparsable")


class Dispatch(unittest.TestCase):
    def test_the_worker_dispatches_the_request_key_and_wraps_the_answer(self):
        out = reactions_worker.handle({"routeProgram": {"op": "apply", "molecule": "CC(=O)c1ccccc1",
                                                        "operation": {"kind": "named", "id": "ketone-reduction"}}})
        self.assertEqual(list(out), ["routeProgram"])
        self.assertEqual(out["routeProgram"]["product"], "CC(O)c1ccccc1")

    def test_the_worker_needs_no_index_for_a_route_program_request(self):
        out = reactions_worker.handle({"routeProgram": {"op": "transforms"}})
        self.assertTrue(out["routeProgram"]["ok"])


class Closures(unittest.TestCase):
    """Two-site transformations: joining two places on ONE carried molecule.

    The substrates are plain small molecules carrying two or three thiols. Ring sizes are asserted
    because a small closure and a large macrocycle are different propositions and the number is the
    only thing that tells them apart; nothing in the toolkit gates on it."""

    # Three arms of different length off one carbon, so each pair closes a different ring.
    TRI = "SCCCC(CCS)CCCCS"
    ARM_1_2 = "[SH:901]CCCC(CC[SH:902])CCCCS"
    ARM_1_3 = "[SH:901]CCCC(CCS)CCCC[SH:902]"
    ARM_2_3 = "SCCCC(CC[SH:901])CCCC[SH:902]"
    PAIR = [{"kind": "handle", "mark": 901}, {"kind": "handle", "mark": 902}]

    def test_the_sidechain_lactam_joins_a_free_amine_and_acid(self):
        out = named("sidechain-macrolactamisation", "NCCCCC(=O)O")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["product"], "O=C1CCCCN1")
        self.assertEqual(out["coProducts"], ["O"])
        self.assertEqual(out["ring"], {"size": 6, "bridgeAtoms": 0})

    def test_the_disulfide_closure_shuts_a_ring_on_a_molecule_with_two_thiols(self):
        out = named("disulfide-closure", "SCCCCCCS")
        self.assertEqual(out["product"], "C1CCCSSCC1")
        # Iodine is the oxidant the entry names, so the byproduct is two of hydrogen iodide and the
        # equation balances as written.
        self.assertEqual(out["coProducts"], ["I", "I"])
        self.assertEqual(out["ring"], {"size": 8, "bridgeAtoms": 0})
        self.assertEqual(out["formula"], "C6H12S2")

    def test_the_bridge_ring_size_follows_the_isomer_of_the_reagent(self):
        spans = {
            "BrCc1ccccc1CBr": ("c1ccc2c(c1)CSCCCCCCSC2", 12, 4),
            "BrCc1cccc(CBr)c1": ("c1cc2cc(c1)CSCCCCCCSC2", 13, 5),
            "BrCc1ccc(CBr)cc1": ("c1cc2ccc1CSCCCCCCSC2", 14, 6),
        }
        for reagent, (product, size, bridge) in spans.items():
            with self.subTest(reagent):
                out = named("bis-halomethyl-bridge", "SCCCCCCS", [reagent])
                self.assertEqual(out["product"], product)
                self.assertEqual(out["coProducts"], ["Br", "Br"])
                self.assertEqual(out["ring"], {"size": size, "bridgeAtoms": bridge})
        # The three spans really are three different rings, not one answer three times.
        self.assertEqual(len({p for p, _size, _bridge in spans.values()}), 3)

    def test_three_thiols_need_two_marks_and_the_marks_pick_which_two_are_joined(self):
        closures = {self.ARM_1_2: ("SCCCCC1CCCSSCC1", 8),
                    self.ARM_1_3: ("SCCC1CCCCSSCCC1", 10),
                    self.ARM_2_3: ("SCCCC1CCCCSSCC1", 9)}
        self.assertEqual(len({product for product, _size in closures.values()}), 3)
        for handle, (product, size) in closures.items():
            with self.subTest(handle):
                out = apply(moleculeHandle=handle, operation={"kind": "named", "id": "disulfide-closure"},
                            sites=self.PAIR)
                self.assertEqual(out["product"], product)
                self.assertEqual(out["ring"]["size"], size)
                # Not either of the other two closures the same molecule could have made.
                for other, _other_size in closures.values():
                    if other != product:
                        self.assertNotEqual(out["product"], other)

    def test_the_bridge_too_joins_only_the_two_marked_thiols(self):
        closures = {self.ARM_1_2: ("SCCCCC1CCCSCc2ccc(cc2)CSCC1", 14),
                    self.ARM_1_3: ("SCCC1CCCCSCc2ccc(cc2)CSCCC1", 16),
                    self.ARM_2_3: ("SCCCC1CCCCSCc2ccc(cc2)CSCC1", 15)}
        self.assertEqual(len({product for product, _size in closures.values()}), 3)
        for handle, (product, size) in closures.items():
            with self.subTest(handle):
                out = apply(moleculeHandle=handle, operation={"kind": "named", "id": "bis-halomethyl-bridge"},
                            reagents=["BrCc1ccc(CBr)cc1"], sites=self.PAIR)
                self.assertEqual(out["product"], product)
                self.assertEqual(out["ring"], {"size": size, "bridgeAtoms": 6})
                self.assertEqual(out["coProducts"], ["Br", "Br"])

    def test_the_unsymmetrical_bridge_selects_the_named_regioisomer(self):
        # Two inequivalent thiols on one chain. The two products differ only in which sulfur is
        # bonded to the bromomethyl ortho to the carboxylic acid.
        handle = "[SH:901]CCCCC([SH:902])C"
        reagent = "O=C(O)c1ccc(CBr)cc1CBr"
        ortho = apply(moleculeHandle=handle,
                      operation={"kind": "named", "id": "mdbx-staple-ortho"},
                      reagents=[reagent], sites=self.PAIR)
        para = apply(moleculeHandle=handle,
                     operation={"kind": "named", "id": "mdbx-staple-para"},
                     reagents=[reagent], sites=self.PAIR)
        self.assertTrue(ortho.get("ok"), ortho)
        self.assertTrue(para.get("ok"), para)
        self.assertNotEqual(ortho["product"], para["product"])
        self.assertEqual(ortho["selected"], {"site": 0, "reagentMap": 5})
        self.assertEqual(para["selected"], {"site": 0, "reagentMap": 4})
        self.assertEqual(ortho["product"], "CC1CCCCSCc2cc(ccc2C(=O)O)CS1")
        self.assertEqual(para["product"], "CC1CCCCSCc2ccc(C(=O)O)c(c2)CS1")
        self.assertEqual(ortho["coProducts"], ["Br", "Br"])

    def test_the_site_order_controls_which_thiol_takes_the_ortho_position(self):
        handle = "[SH:901]CCCCC([SH:902])C"
        reagent = "O=C(O)c1ccc(CBr)cc1CBr"
        forward = apply(moleculeHandle=handle,
                        operation={"kind": "named", "id": "mdbx-staple-ortho"},
                        reagents=[reagent], sites=self.PAIR)
        reverse = apply(moleculeHandle=handle,
                        operation={"kind": "named", "id": "mdbx-staple-ortho"},
                        reagents=[reagent],
                        sites=[{"kind": "handle", "mark": 902},
                               {"kind": "handle", "mark": 901}])
        self.assertTrue(forward.get("ok"), forward)
        self.assertTrue(reverse.get("ok"), reverse)
        self.assertEqual(reverse["product"], "CC1CCCCSCc2ccc(C(=O)O)c(c2)CS1")
        self.assertNotEqual(forward["product"], reverse["product"])

    def test_a_selecting_closure_needs_both_named_sites(self):
        out = named("mdbx-staple-ortho", "SCCCCC(S)C", ["O=C(O)c1ccc(CBr)cc1CBr"])
        self.assertEqual(out["error"], "unparsable")
        self.assertIn("needs both closure sites named", out["message"])

    def test_a_closure_with_no_sites_named_is_ambiguous_when_several_pairs_could_shut(self):
        out = named("disulfide-closure", self.TRI)
        self.assertEqual(out["error"], "ambiguous-site")
        self.assertIn("3 places", out["message"])

    def test_naming_one_of_two_sites_is_refused(self):
        out = apply(moleculeHandle=self.ARM_1_2, operation={"kind": "named", "id": "disulfide-closure"},
                    sites=[{"kind": "handle", "mark": 901}])
        self.assertEqual(out["error"], "unparsable")
        self.assertIn("joins 2 sites and 1 was named", out["message"])

    def test_a_one_site_transformation_still_refuses_two_sites(self):
        out = named("ketone-reduction", "CC(=O)c1ccccc1",
                    site=[{"kind": "phrase", "phrase": "ketone"}, {"kind": "handle", "mark": 901}])
        self.assertEqual(out["error"], "unparsable")
        self.assertIn("one site per operation", out["message"])

    def test_a_mark_that_no_longer_exists_is_an_absent_site(self):
        out = apply(moleculeHandle=self.ARM_1_2, operation={"kind": "named", "id": "disulfide-closure"},
                    sites=[{"kind": "handle", "mark": 901}, {"kind": "handle", "mark": 907}])
        self.assertEqual(out["error"], "absent-site")
        self.assertIn("907", out["message"])

    def test_a_mark_on_the_wrong_group_is_refused_before_anything_runs(self):
        out = apply(moleculeHandle="[CH3:901]C(=O)CCCS",
                    operation={"kind": "named", "id": "disulfide-closure"},
                    sites=[{"kind": "handle", "mark": 901}, {"kind": "phrase", "phrase": "thiol"}])
        self.assertEqual(out["error"], "no-match")
        self.assertIn("two thiol sites", out["message"])

    def test_a_closure_needs_its_reagent(self):
        out = named("bis-halomethyl-bridge", "SCCCCCCS")
        self.assertEqual(out["error"], "no-match")
        self.assertIn("bis(halomethyl)arene", out["message"])

    def test_the_closure_marks_the_new_bond_and_the_bridge_and_takes_the_site_marks(self):
        out = apply(moleculeHandle=self.ARM_1_2, operation={"kind": "named", "id": "bis-halomethyl-bridge"},
                    reagents=["BrCc1ccc(CBr)cc1"], sites=self.PAIR, markAs=903)
        self.assertEqual(out["product"], "SCCCCC1CCCSCc2ccc(cc2)CSCC1")
        # 903 covers the two new bonds and the arene it bridged with, so it takes the two site
        # marks with it: they marked exactly the atoms the closure acted on.
        self.assertEqual(out["marks"], [903])
        # The two new bonds and the bridge: both sulfurs, both new CH2 and the four arene carbons
        # the ring runs through. NOT the carried molecule's own stretch of the ring — marking that
        # would put the mark over half the molecule and take every other mark with it.
        self.assertEqual(out["productHandle"].count(":903]"), 8)
        self.assertLess(8, out["ring"]["size"])
        self.assertNotIn(":", out["product"])
        self.assertNotIn(":", "".join(out["coProducts"]))
        self.assertEqual(out["sites"], [{"phrase": None, "atoms": [0], "mark": 901},
                                        {"phrase": None, "atoms": [7], "mark": 902}])

    def test_the_named_pair_is_reached_however_many_copies_the_molecule_carries(self):
        """The cost bound and its correctness in one: the competing copies are protected before
        anything runs, so the work does not grow with the molecule and the outcome cap can never
        cut off the pair the program named."""
        from rdkit import Chem

        plain = "C" + "".join("CC(S)" for _ in range(8)) + "CC"
        mol = Chem.MolFromSmiles(plain)
        thiols = mol.GetSubstructMatches(Chem.MolFromSmarts("[SX2H1]"))
        self.assertEqual(len(thiols), 8)
        marked = Chem.Mol(mol)
        marked.GetAtomWithIdx(thiols[0][0]).SetAtomMapNum(901)
        marked.GetAtomWithIdx(thiols[-1][0]).SetAtomMapNum(902)

        out = apply(moleculeHandle=Chem.MolToSmiles(marked),
                    operation={"kind": "named", "id": "disulfide-closure"}, sites=self.PAIR)
        self.assertEqual(out["product"], "CCC1CC(S)CC(S)CC(S)CC(S)CC(S)CC(S)CC(CC)SS1")
        self.assertEqual(out["ring"], {"size": 17, "bridgeAtoms": 0})
        # Unaimed, the same molecule offers 16 closures and the toolkit refuses to choose.
        loose = apply(molecule=plain, operation={"kind": "named", "id": "disulfide-closure"})
        self.assertEqual(loose["error"], "ambiguous-site")
        self.assertIn("16 places", loose["message"])


class Handles(unittest.TestCase):
    """Provenance marks: acting at the place an earlier operation acted."""

    def test_three_of_the_same_group_need_a_mark_and_the_mark_picks_the_right_one(self):
        seeded = named("ester-formation", "COC(=O)c1ccc(C(=O)O)c(C(=O)OCCC)c1", ["CCO"], markAs=901)
        self.assertEqual(seeded["product"], "CCCOC(=O)c1cc(C(=O)OC)ccc1C(=O)OCC")
        self.assertEqual(seeded["marks"], [901])

        by_phrase = apply(moleculeHandle=seeded["productHandle"],
                          operation={"kind": "named", "id": "ester-hydrolysis"},
                          site={"kind": "phrase", "phrase": "ester"})
        self.assertEqual(by_phrase["error"], "ambiguous-site")
        self.assertIn("3 places", by_phrase["message"])

        by_mark = apply(moleculeHandle=seeded["productHandle"],
                        operation={"kind": "named", "id": "ester-hydrolysis"},
                        site={"kind": "handle", "mark": 901})
        # The ethyl ester the mark sits on, not the methyl or the propyl one beside it.
        self.assertEqual(by_mark["product"], "CCCOC(=O)c1cc(C(=O)OC)ccc1C(=O)O")
        self.assertNotEqual(by_mark["product"], "CCCOC(=O)c1cc(C(=O)O)ccc1C(=O)OCC")
        self.assertNotEqual(by_mark["product"], "CCOC(=O)c1ccc(C(=O)OC)cc1C(=O)O")
        self.assertEqual(by_mark["coProducts"], ["CCO"])

    def test_four_operations_each_at_the_site_the_previous_one_made(self):
        step = named("primary-alcohol-oxidation", "COC(=O)c1ccc(CO)cc1", markAs=901)
        self.assertEqual(step["product"], "COC(=O)c1ccc(C=O)cc1")
        self.assertEqual(step["marks"], [901])

        step = apply(moleculeHandle=step["productHandle"],
                     operation={"kind": "named", "id": "aldehyde-oxidation"},
                     site={"kind": "handle", "mark": 901}, markAs=902)
        self.assertEqual(step["product"], "COC(=O)c1ccc(C(=O)O)cc1")
        self.assertEqual(step["marks"], [901, 902])

        step = apply(moleculeHandle=step["productHandle"],
                     operation={"kind": "named", "id": "ester-formation"}, reagents=["CCO"],
                     site={"kind": "handle", "mark": 902}, markAs=903)
        self.assertEqual(step["product"], "CCOC(=O)c1ccc(C(=O)OC)cc1")
        # 903 took 902's atoms, because this operation acted on exactly what 902 marked. An atom
        # holds one mark, so the response says which marks are left rather than keeping both.
        self.assertEqual(step["marks"], [901, 903])

        # Two esters now, so nothing but a mark can say which one.
        self.assertEqual(apply(moleculeHandle=step["productHandle"],
                               operation={"kind": "named", "id": "ester-hydrolysis"},
                               site={"kind": "phrase", "phrase": "ester"})["error"], "ambiguous-site")
        last = apply(moleculeHandle=step["productHandle"],
                     operation={"kind": "named", "id": "ester-hydrolysis"},
                     site={"kind": "handle", "mark": 903})
        self.assertEqual(last["product"], "COC(=O)c1ccc(C(=O)O)cc1")
        self.assertEqual(last["coProducts"], ["CCO"])
        self.assertEqual(last["marks"], [901, 903])

    def test_two_marks_on_two_arms_each_address_their_own_arm(self):
        first = named("aldehyde-oxidation", "O=Cc1ccc(C(=O)OC)cc1C", markAs=901)
        self.assertEqual(first["product"], "COC(=O)c1ccc(C(=O)O)c(C)c1")
        second = apply(moleculeHandle=first["productHandle"],
                       operation={"kind": "named", "id": "ester-hydrolysis"},
                       site={"kind": "phrase", "phrase": "ester"}, markAs=902)
        self.assertEqual(second["product"], "Cc1cc(C(=O)O)ccc1C(=O)O")
        # Disjoint arms, so neither mark took anything from the other.
        self.assertEqual(second["marks"], [901, 902])

        self.assertEqual(apply(moleculeHandle=second["productHandle"],
                               operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                               site={"kind": "phrase", "phrase": "carboxylic acid"})["error"], "ambiguous-site")
        at_901 = apply(moleculeHandle=second["productHandle"],
                       operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                       site={"kind": "handle", "mark": 901})
        at_902 = apply(moleculeHandle=second["productHandle"],
                       operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                       site={"kind": "handle", "mark": 902})
        self.assertEqual(at_901["product"], "Cc1cc(C(=O)O)ccc1C(=O)Cl")
        self.assertEqual(at_902["product"], "Cc1cc(C(=O)Cl)ccc1C(=O)O")
        self.assertNotEqual(at_901["product"], at_902["product"])

    def test_a_mark_survives_six_operations_elsewhere_and_still_addresses_its_own_site(self):
        """The mid-chain case: the mark is set first, the molecule then goes through six operations
        on another arm, and the seventh acts at the original mark."""
        step = named("aldehyde-oxidation", "O=Cc1ccc(C(=O)O)cc1CO", markAs=901)
        self.assertEqual(step["product"], "O=C(O)c1ccc(C(=O)O)c(CO)c1")
        self.assertEqual(step["marks"], [901])
        elsewhere = [("primary-alcohol-oxidation", "primary alcohol"), ("aldehyde-reduction", "aldehyde")] * 3
        for transform_id, phrase in elsewhere:
            step = apply(moleculeHandle=step["productHandle"],
                         operation={"kind": "named", "id": transform_id},
                         site={"kind": "phrase", "phrase": phrase})
            self.assertTrue(step.get("ok"), step)
            self.assertEqual(step["marks"], [901], step)
        self.assertEqual(step["product"], "O=C(O)c1ccc(C(=O)O)c(CO)c1")

        # Two carboxylic acids by now, and only the mark knows which one came from the aldehyde.
        self.assertEqual(apply(moleculeHandle=step["productHandle"],
                               operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                               site={"kind": "phrase", "phrase": "carboxylic acid"})["error"], "ambiguous-site")
        out = apply(moleculeHandle=step["productHandle"],
                    operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                    site={"kind": "handle", "mark": 901})
        self.assertEqual(out["product"], "O=C(O)c1ccc(C(=O)Cl)c(CO)c1")
        # The other acid, marked by hand for contrast, gives a different molecule.
        other = apply(moleculeHandle="O=[C:901]([OH:901])c1ccc(C(=O)O)c(CO)c1",
                      operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                      site={"kind": "handle", "mark": 901})
        self.assertEqual(other["product"], "O=C(Cl)c1ccc(C(=O)O)c(CO)c1")
        self.assertNotEqual(out["product"], other["product"])

    def test_two_marks_do_not_drift_over_eighteen_operations_elsewhere(self):
        """The property most likely to fail quietly, so it is tested at the depth a real route has.

        Three arms on one ring. Two of them are marked, the third is then oxidised and reduced
        eight times over, and at the end each mark still addresses its own arm and nothing else."""
        step = named("aldehyde-oxidation", "O=Cc1cc(CO)c(C(=O)OC)cc1C", markAs=901)
        self.assertEqual(step["product"], "COC(=O)c1cc(C)c(C(=O)O)cc1CO")
        step = apply(moleculeHandle=step["productHandle"],
                     operation={"kind": "named", "id": "ester-hydrolysis"},
                     site={"kind": "phrase", "phrase": "ester"}, markAs=902)
        settled = step["product"]
        self.assertEqual(settled, "Cc1cc(C(=O)O)c(CO)cc1C(=O)O")
        self.assertEqual(step["marks"], [901, 902])

        elsewhere = [("primary-alcohol-oxidation", "primary alcohol"), ("aldehyde-reduction", "aldehyde")] * 8
        for at, (transform_id, phrase) in enumerate(elsewhere):
            step = apply(moleculeHandle=step["productHandle"],
                         operation={"kind": "named", "id": transform_id},
                         site={"kind": "phrase", "phrase": phrase})
            self.assertTrue(step.get("ok"), (at, step))
            self.assertEqual(step["marks"], [901, 902], at)
        self.assertEqual(step["product"], settled)

        self.assertEqual(apply(moleculeHandle=step["productHandle"],
                               operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                               site={"kind": "phrase", "phrase": "carboxylic acid"})["error"], "ambiguous-site")
        at_901 = apply(moleculeHandle=step["productHandle"],
                       operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                       site={"kind": "handle", "mark": 901})
        at_902 = apply(moleculeHandle=step["productHandle"],
                       operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                       site={"kind": "handle", "mark": 902})
        self.assertEqual(at_901["product"], "Cc1cc(C(=O)O)c(CO)cc1C(=O)Cl")
        self.assertEqual(at_902["product"], "Cc1cc(C(=O)Cl)c(CO)cc1C(=O)O")

    def test_a_mark_that_is_not_there_is_an_absent_site(self):
        out = named("ketone-reduction", "CC(=O)C", site={"kind": "handle", "mark": 999})
        self.assertEqual(out["error"], "absent-site")
        self.assertIn("999", out["message"])

    def test_a_mark_in_two_separate_places_is_ambiguous(self):
        out = apply(moleculeHandle="[CH3:901]OC(=O)c1ccc(C(=O)O[CH3:901])cc1",
                    operation={"kind": "named", "id": "ester-hydrolysis"},
                    site={"kind": "handle", "mark": 901})
        self.assertEqual(out["error"], "ambiguous-site")
        self.assertIn("2 separate places", out["message"])

    def test_no_mark_ever_reaches_the_molecule_or_the_product(self):
        out = named("aldehyde-oxidation", "O=Cc1ccc(C(=O)OC)cc1C", markAs=901)
        self.assertNotIn(":", out["product"])
        self.assertNotIn("901", out["product"])
        for co_product in out["coProducts"]:
            self.assertNotIn(":", co_product)
        # The handle is where the mark lives, and it is a different string from the product.
        self.assertIn(":901]", out["productHandle"])
        self.assertNotEqual(out["productHandle"], out["product"])
        onward = apply(moleculeHandle=out["productHandle"],
                       operation={"kind": "named", "id": "ester-hydrolysis"},
                       site={"kind": "phrase", "phrase": "ester"})
        self.assertNotIn(":", onward["product"])
        self.assertNotIn(":", "".join(onward["coProducts"]))

    def test_an_unmarked_product_has_a_handle_equal_to_itself(self):
        out = named("ketone-reduction", "CC(=O)c1ccccc1")
        self.assertEqual(out["marks"], [])
        self.assertEqual(out["productHandle"], out["product"])

    def test_a_map_number_in_a_plain_molecule_is_not_provenance(self):
        # `molecule` is contracted to be clean, so a stray number in one is cleared rather than
        # read as a mark the caller never claimed.
        out = apply(molecule="[CH3:901]OC(=O)c1ccccc1",
                    operation={"kind": "named", "id": "ester-hydrolysis"},
                    site={"kind": "handle", "mark": 901})
        self.assertEqual(out["error"], "absent-site")

    def test_the_handle_is_preferred_over_the_plain_molecule(self):
        out = apply(molecule="CC(=O)c1ccccc1", moleculeHandle="[CH3:901]C(=O)CCCC(C)=O",
                    operation={"kind": "named", "id": "ketone-reduction"},
                    site={"kind": "handle", "mark": 901})
        self.assertEqual(out["product"], "CC(=O)CCCC(C)O")

    def test_a_site_list_holds_one_today_and_says_so_when_given_two(self):
        one = named("ketone-reduction", "CC(=O)c1ccccc1", site=[{"kind": "phrase", "phrase": "ketone"}])
        self.assertEqual(one["product"], "CC(O)c1ccccc1")
        two = named("ketone-reduction", "CC(=O)c1ccccc1",
                    site=[{"kind": "phrase", "phrase": "ketone"}, {"kind": "handle", "mark": 901}])
        self.assertEqual(two["error"], "unparsable")
        self.assertIn("one site", two["message"])

    def test_the_plural_key_the_adapter_sends_is_read_too(self):
        # The adapter sends `sites`; ignoring it would drop the handle and fall back to the
        # transformation's own phrase, which is the one way a site can go silently unhonoured.
        marked = named("aldehyde-oxidation", "O=Cc1ccc(C(=O)OC)cc1C", markAs=901)
        out = route_program.handle({"op": "apply", "moleculeHandle": marked["productHandle"],
                                    "operation": {"kind": "named", "id": "acid-to-acyl-chloride"},
                                    "sites": [{"kind": "handle", "mark": 901}]})
        self.assertEqual(out["site"]["mark"], 901)
        self.assertEqual(out["product"], "COC(=O)c1ccc(C(=O)Cl)c(C)c1")
        missing = route_program.handle({"op": "apply", "molecule": "CC(=O)C",
                                        "operation": {"kind": "named", "id": "ketone-reduction"},
                                        "sites": [{"kind": "handle", "mark": 999}]})
        self.assertEqual(missing["error"], "absent-site")

    def test_a_mark_must_be_a_whole_number_in_range(self):
        for bad in ("nine", 0, -3, 10 ** 9, 1.5):
            with self.subTest(bad):
                self.assertEqual(named("ketone-reduction", "CC(=O)c1ccccc1", markAs=bad)["error"], "unparsable")
        self.assertEqual(named("ketone-reduction", "CC(=O)c1ccccc1",
                               site={"kind": "handle", "mark": "nine"})["error"], "unparsable")

    def test_a_handle_site_is_reported_back_with_its_mark(self):
        marked = named("aldehyde-oxidation", "O=Cc1ccc(C(=O)OC)cc1C", markAs=901)
        out = apply(moleculeHandle=marked["productHandle"],
                    operation={"kind": "named", "id": "acid-to-acyl-chloride"},
                    site={"kind": "handle", "mark": 901})
        self.assertEqual(out["site"]["mark"], 901)
        self.assertIsNone(out["site"]["phrase"])
        self.assertTrue(out["site"]["atoms"])

    def test_describe_reports_the_marks_a_handle_still_holds(self):
        out = route_program.handle({"op": "describe",
                                    "moleculeHandle": "O=C(O)c1ccc([C:901](=O)[OH:901])c(CO)c1"})
        self.assertEqual(out["marks"], [901])
        self.assertIn("marks held: 901", out["summary"])
        self.assertIn("carboxylic acid (2)", out["summary"])
        self.assertEqual(route_program.handle({"op": "describe", "molecule": "CC(=O)C"})["marks"], [])


@unittest.skipUnless(os.environ.get("ROUTE_PROGRAM_TEST_INDEX"),
                     "set ROUTE_PROGRAM_TEST_INDEX to an index directory holding retro-templates.tsv.zst")
class ReversedIndexTemplate(unittest.TestCase):
    """The second-class path: our templates are retro, so forward use means swapping the sides."""

    index = os.environ.get("ROUTE_PROGRAM_TEST_INDEX", "")
    NITRO = "[NH2;D1;+0:1]-[c:2]>>O=[N+;H0;D3:1](-[O-])-[c:2]"

    def test_a_retro_template_reversed_makes_the_product_it_was_derived_from(self):
        out = apply(molecule="O=[N+]([O-])c1ccccc1",
                    operation={"kind": "template", "id": self.NITRO, "indexDir": self.index})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["product"], "Nc1ccccc1")

    def test_a_template_can_be_asked_for_by_digest(self):
        import hashlib

        digest = hashlib.sha1(self.NITRO.encode()).hexdigest()[:16]
        out = apply(molecule="O=[N+]([O-])c1ccccc1",
                    operation={"kind": "template", "id": digest, "indexDir": self.index})
        self.assertEqual(out.get("product"), "Nc1ccccc1")

    def test_a_template_the_index_does_not_hold_is_unknown(self):
        out = apply(molecule="O=[N+]([O-])c1ccccc1",
                    operation={"kind": "template", "id": "[C:1]>>[C:1]", "indexDir": self.index})
        self.assertEqual(out["error"], "unknown-template")


class TemplateRows(unittest.TestCase):
    """The templates file has gained a column before and will again.

    Splitting into exactly three columns put a newer file's fourth column at the front of every
    SMARTS, so every pattern failed to parse and the entire library was dropped — a store that read
    as EMPTY rather than as unreadable, which is the worst way for this to fail. The pattern cannot
    contain a tab, so the last field is the pattern whatever else is there."""

    SMARTS = "[NH2;D1;+0:1]-[c:2]>>O=[N+;H0;D3:1](-[O-])-[c:2]"

    def test_three_columns(self):
        self.assertEqual(reactions_worker._template_row(f"12\t1\t{self.SMARTS}"),
                         ("12", "1", self.SMARTS))

    def test_four_columns_with_a_radius_between(self):
        self.assertEqual(reactions_worker._template_row(f"12\t1\t2\t{self.SMARTS}"),
                         ("12", "1", self.SMARTS))

    def test_a_column_added_in_future_does_not_break_it(self):
        self.assertEqual(reactions_worker._template_row(f"12\t1\t2\tsomething\t{self.SMARTS}"),
                         ("12", "1", self.SMARTS))

    def test_the_trailing_newline_is_not_part_of_the_pattern(self):
        self.assertEqual(reactions_worker._template_row(f"12\t1\t2\t{self.SMARTS}\n")[2],
                         self.SMARTS)

    def test_the_pattern_from_either_shape_parses(self):
        for line in (f"12\t1\t{self.SMARTS}", f"12\t1\t2\t{self.SMARTS}"):
            smarts = reactions_worker._template_row(line)[2]
            self.assertIsNotNone(Chem.MolFromSmarts(smarts.split(">>")[0]), line)


class SiteEnvironment(unittest.TestCase):
    """Telling a proposal that acted AT the named place from one that merely matched there.

    The template filter decides which templates run, not where they are applied, so most surviving
    proposals are disconnections elsewhere and they bury the one asked for. A disconnection at the
    site destroys the site's own surroundings, so those surroundings cannot occur in the precursors.

    The radius matters more than it looks: at one that is too small the environment recurs, survives
    the disconnection intact, and every proposal reads as having acted elsewhere. Measured, that
    threw away all 4,020 proposals on one target."""

    CHAIN = "CCCCCCCCNC(=O)CCCCCCCC"

    def test_the_environment_is_smaller_than_the_molecule_and_reparses(self):
        mol = Chem.MolFromSmiles(self.CHAIN)
        smiles = reactions_worker._environment(mol, {8}, 2)
        self.assertIsNotNone(smiles)
        env = Chem.MolFromSmiles(smiles)
        self.assertIsNotNone(env, smiles)
        self.assertLess(env.GetNumAtoms(), mol.GetNumAtoms())

    def test_a_cut_neighbour_becomes_a_dummy_so_the_kept_atom_keeps_its_degree(self):
        mol = Chem.MolFromSmiles(self.CHAIN)
        env = Chem.MolFromSmiles(reactions_worker._environment(mol, {8}, 1))
        self.assertTrue(any(a.GetAtomicNum() == 0 for a in env.GetAtoms()), Chem.MolToSmiles(env))

    def test_an_empty_site_has_no_environment(self):
        self.assertIsNone(reactions_worker._environment(Chem.MolFromSmiles(self.CHAIN), set(), 2))

    def test_a_bigger_radius_keeps_more(self):
        mol = Chem.MolFromSmiles(self.CHAIN)
        sizes = [Chem.MolFromSmiles(reactions_worker._environment(mol, {8}, r)).GetNumAtoms()
                 for r in (1, 2, 3)]
        self.assertEqual(sizes, sorted(sizes))
        self.assertLess(sizes[0], sizes[-1])

    def test_the_query_occurs_exactly_once_in_the_molecule_it_came_from(self):
        mol = Chem.MolFromSmiles(self.CHAIN)
        query = reactions_worker._site_environment(mol, {8})
        self.assertIsNotNone(query)
        self.assertEqual(len(mol.GetSubstructMatches(query, uniquify=True, maxMatches=8)), 1)

    def test_a_repetitive_environment_is_grown_until_it_is_unique(self):
        # a symmetric chain: a small window around one methylene matches in many places, so the
        # radius has to grow before the query says anything about WHICH one
        mol = Chem.MolFromSmiles("OCCCCCCCCCCCCO")
        small = Chem.MolFromSmarts(
            reactions_worker._environment(mol, {6}, 1).replace("[*]", "[*,#1]"))
        self.assertGreater(len(mol.GetSubstructMatches(small, uniquify=True, maxMatches=20)), 1)
        grown = reactions_worker._site_environment(mol, {6})
        if grown is not None:
            self.assertEqual(len(mol.GetSubstructMatches(grown, uniquify=True, maxMatches=8)), 1)

    def test_a_precursor_that_still_holds_the_environment_did_not_act_there(self):
        mol = Chem.MolFromSmiles(self.CHAIN)
        query = reactions_worker._site_environment(mol, {8})
        # the molecule itself obviously still holds it
        self.assertFalse(reactions_worker._acted_at_site(self.CHAIN, query))

    def test_a_precursor_without_the_environment_did_act_there(self):
        mol = Chem.MolFromSmiles(self.CHAIN)
        query = reactions_worker._site_environment(mol, {8})
        # the amide cut back to the amine and the acid: the environment is gone from both
        self.assertTrue(reactions_worker._acted_at_site("CCCCCCCCN.OC(=O)CCCCCCCC", query))

    def test_one_precursor_holding_it_is_enough_to_reject_the_whole_set(self):
        mol = Chem.MolFromSmiles(self.CHAIN)
        query = reactions_worker._site_environment(mol, {8})
        self.assertFalse(reactions_worker._acted_at_site(f"CO.{self.CHAIN}", query))


class DisconnectionSite(unittest.TestCase):
    """Marking a target says WHERE a disconnection is wanted, which lets the retro pass skip the
    templates that are found only somewhere else.

    Tested on the two pure functions rather than through a whole pass, because a template library is
    local data that never ships with the repository. The properties the saving rests on are here:
    the marks are not carried into the molecule that gets searched, the site is the atoms they sat
    on, and a template found only away from the site is rejected while the same template on an
    unmarked target is kept."""

    def test_an_unmarked_target_has_no_site_and_keeps_its_atoms(self):
        mol, site, canonical = reactions_worker._site_of("CC(=O)OCC")
        self.assertEqual(site, frozenset())
        self.assertEqual(canonical[0], "CCOC(C)=O")
        self.assertEqual(canonical[1], [])

    def test_marks_give_the_site_and_are_stripped_from_the_molecule(self):
        mol, site, canonical = reactions_worker._site_of("CC(=O)O[CH2:901]C")
        self.assertEqual(len(site), 1)
        # the molecule that is searched and reported carries no map numbers
        self.assertEqual(canonical[0], "CCOC(C)=O")
        self.assertEqual(mol.GetAtomWithIdx(next(iter(site))).GetSymbol(), "C")

    def test_the_reported_site_indexes_the_canonical_target_not_the_input(self):
        """The caller holds `target`, so the indices have to be its own."""
        mol, site, (smiles, reported) = reactions_worker._site_of("CC(=O)O[CH2:901]C")
        marked_atom = Chem.MolFromSmiles(smiles).GetAtomWithIdx(reported[0])
        self.assertEqual(marked_atom.GetSymbol(), "C")
        # the methylene of the ethyl: two heavy neighbours, two hydrogens
        self.assertEqual(marked_atom.GetTotalNumHs(), 2)
        self.assertEqual(sorted(n.GetSymbol() for n in marked_atom.GetNeighbors()), ["C", "O"])

    def test_the_reported_site_is_every_marked_atom_and_no_other(self):
        _, site, (smiles, reported) = reactions_worker._site_of("[CH3:901]C(=O)O[CH2:902]C")
        self.assertEqual(len(site), 2)
        self.assertEqual(len(reported), 2)
        canonical = Chem.MolFromSmiles(smiles)
        self.assertTrue(all(0 <= i < canonical.GetNumAtoms() for i in reported))

    def test_without_a_site_any_place_counts(self):
        mol, site, _ = reactions_worker._site_of("OCCCCCCO")
        alcohol = Chem.MolFromSmarts("[OX2H1]")
        self.assertTrue(reactions_worker._at_site(mol, alcohol, site))

    def test_a_pattern_found_only_away_from_the_site_is_rejected(self):
        # one end marked; the query is pinned to the OTHER kind of group, which is at neither end
        mol, site, _ = reactions_worker._site_of("[OH:901]CCCCCCO")
        self.assertEqual(len(site), 1)
        self.assertTrue(reactions_worker._at_site(mol, Chem.MolFromSmarts("[OX2H1]"), site))
        self.assertFalse(reactions_worker._at_site(mol, Chem.MolFromSmarts("[NX3]"), site))

    def test_a_pattern_found_at_the_site_among_several_places_is_kept(self):
        # a symmetric diol: the alcohol query matches twice, and only one match is at the mark
        mol, site, _ = reactions_worker._site_of("[OH:901]CCCCCCO")
        alcohol = Chem.MolFromSmarts("[OX2H1]")
        self.assertEqual(len(mol.GetSubstructMatches(alcohol, uniquify=True)), 2)
        self.assertTrue(reactions_worker._at_site(mol, alcohol, site))

    def test_a_pattern_that_spans_the_site_counts_even_when_the_mark_is_not_its_anchor(self):
        # the mark is on the carbon; the query starts at the oxygen and reaches it
        mol, site, _ = reactions_worker._site_of("CC(=O)O[CH2:901]C")
        ester = Chem.MolFromSmarts("[CX3](=O)[OX2][CX4]")
        self.assertTrue(reactions_worker._at_site(mol, ester, site))

    def test_a_target_that_does_not_parse_gives_no_molecule(self):
        mol, site, canonical = reactions_worker._site_of("not a molecule")
        self.assertIsNone(mol)
        self.assertEqual(site, frozenset())
        self.assertEqual(canonical, ())


class SuppliedConditions(unittest.TestCase):
    """A transformation may declare the conditions it implies, and they must not enter the balance.

    Why, from the independent chemistry review on 2026-10-14 (claude-opus-5, blind to the app's
    verdict): it raised against BOTH reviewed routes that every acidic deprotection delivers the
    amine as its ammonium salt and the following coupling "as written contains no base, so the
    amine is non-nucleophilic". The route was unrunnable while the engine called it correct.

    The fix has to land in the AGENT slot, not a reaction slot. A reaction slot is balance-bearing
    -- `cbz-removal` says so in its own summary, "the hydrogen is written as a reactant so the
    equation balances" -- so a base put there would unbalance every coupling unless the protonated
    base were also written as a product, which is a far larger change. The balancer's own error
    text names the right place: "If they are catalysts and not consumed, list them under Agents
    instead."
    """

    CHAIN = "COC(=O)CN"                                    # a growing chain, free amine
    BOC_ALA = "CC(C)(C)OC(=O)N[C@@H](C)C(=O)O"             # the incoming residue

    def test_the_coupling_supplies_a_base_as_an_agent(self):
        out = apply(molecule=self.CHAIN, operation={"kind": "named", "id": "n-peptide-coupling"},
                    reagents=[self.BOC_ALA])
        self.assertTrue(out["ok"], out)
        # The acid fills the declared slot, so it is a co-REACTANT and balance-bearing.
        self.assertEqual(len(out["coReactants"]), 1, out["coReactants"])
        # The base is a condition: present, and in the slot the balance ignores.
        self.assertEqual(out["agents"], ["CCN(C(C)C)C(C)C"], out["agents"])
        self.assertNotIn("CCN(C(C)C)C(C)C", out["coReactants"])

    def test_a_caller_reagent_beyond_the_slots_still_becomes_an_agent(self):
        """The supplied conditions are appended to the caller's surplus, not substituted for it."""
        out = apply(molecule=self.CHAIN, operation={"kind": "named", "id": "n-peptide-coupling"},
                    reagents=[self.BOC_ALA, "CO"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["agents"], ["CO", "CCN(C(C)C)C(C)C"], out["agents"])

    def test_a_transformation_without_conditions_declares_no_agents(self):
        out = apply(molecule="CC(C)(C)OC(=O)NCC(=O)OC", operation={"kind": "named", "id": "boc-removal"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["agents"], [], out["agents"])


class FamilyVerbs(unittest.TestCase):
    """A family verb names the intent and the toolkit picks the member the molecule fits.

    Why, measured 2026-10-14: this is the ONE error that survived turning thinking off. A route
    installed Cbz on line 3 and asked for `boc-removal` on line 4; the verb matched nothing, and
    because a statement that produces nothing leaves every later statement without an input, that
    single line left 15 of 17 steps unbuilt. The model was being asked to remember which group it
    had installed three lines earlier, which is bookkeeping -- the work this toolkit exists to take
    over, and the work the reasoning tokens were being spent on.

    Dispatch adds no chemistry: each member is a curated verb with its own tests above.
    """

    GLY_OME = "COC(=O)CN"

    def deprotect(self, molecule):
        return apply(molecule=molecule, operation={"kind": "named", "id": "n-deprotect"})

    def test_it_picks_the_group_the_molecule_actually_carries(self):
        for label, molecule, phrase, member in (
            ("cbz", "O=C(OCc1ccccc1)NCC(=O)OC", "cbz carbamate", "cbz-removal"),
            ("boc", "CC(C)(C)OC(=O)NCC(=O)OC", "boc carbamate", "boc-removal"),
            ("fmoc", "O=C(OCC1c2ccccc2-c2ccccc21)NCC(=O)OC", "fmoc carbamate", "fmoc-removal"),
        ):
            with self.subTest(label):
                out = self.deprotect(molecule)
                self.assertTrue(out.get("ok"), out)
                # The member's own site, not the family's: the family declares none.
                self.assertEqual(out["site"]["phrase"], phrase)
                self.assertEqual(out["product"], self.GLY_OME)
                # And the member is NAMED machine-readably, not only through its site phrase. The
                # report records this id as the step's transform and the hazard bridge looks that id
                # up, so a reply that named only the family left every gate on the step silent.
                self.assertEqual(out["applied"], member)

    def test_two_different_groups_are_refused_rather_than_guessed(self):
        # Fmoc-Lys(Boc)-OH, from the user's own prompts. Which group the route means is intent, and
        # inferring it would be wrong silently -- the rule the site resolver already follows.
        out = self.deprotect("O=C(OCC1c2ccccc2-c2ccccc21)N[C@@H](CCCCNC(=O)OC(C)(C)C)C(=O)O")
        self.assertEqual(out["error"], "ambiguous-site")
        self.assertIn("fmoc carbamate", out["message"])
        self.assertIn("boc carbamate", out["message"])
        # It must name the verbs that WOULD settle it, or the author has nowhere to go.
        self.assertIn("fmoc-removal", out["message"])
        self.assertIn("boc-removal", out["message"])

    def test_no_protecting_group_says_so(self):
        out = self.deprotect(self.GLY_OME)
        self.assertEqual(out["error"], "absent-site")
        self.assertIn("none of the groups", out["message"])

    def test_the_specific_removals_still_work_on_their_own(self):
        """The family is an addition, not a replacement: naming the member must keep working."""
        out = apply(molecule="CC(C)(C)OC(=O)NCC(=O)OC",
                    operation={"kind": "named", "id": "boc-removal"})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["product"], self.GLY_OME)

    def test_a_wrong_specific_removal_still_fails_loudly(self):
        """Dispatch must not make a mis-named member silently succeed -- that would hide the bug
        this verb exists to prevent, rather than fix it."""
        out = apply(molecule="O=C(OCc1ccccc1)NCC(=O)OC",
                    operation={"kind": "named", "id": "boc-removal"})
        self.assertEqual(out["error"], "absent-site")

    def test_applied_is_absent_when_no_member_was_chosen(self):
        """`applied` means "the member the toolkit picked", so it appears nowhere else.

        An explicit member was not picked and a refusal picked nothing. Inventing the key on either
        would make it indistinguishable from a real dispatch, and the app's adapter prefers the key
        when it is there -- so the report would record an id the toolkit never applied.
        """
        explicit = apply(molecule="CC(C)(C)OC(=O)NCC(=O)OC",
                         operation={"kind": "named", "id": "boc-removal"})
        self.assertTrue(explicit.get("ok"), explicit)
        self.assertNotIn("applied", explicit)

        for label, molecule in (
            ("two groups", "O=C(OCC1c2ccccc2-c2ccccc21)N[C@@H](CCCCNC(=O)OC(C)(C)C)C(=O)O"),
            ("no group", self.GLY_OME),
        ):
            with self.subTest(label):
                out = self.deprotect(molecule)
                self.assertFalse(out.get("ok"), out)
                self.assertNotIn("applied", out)


class EveryMatchingSite(unittest.TestCase):
    """`site="every ester"` is one transformation at every place that phrase matches.

    Why, measured 2026-10-14 on chainP-8: a route masked two side-chain hydroxyls and wrote ONE
    `ester-hydrolysis` to free both. That is correct chemistry -- one saponification takes both --
    against a grammar of one site per line, so the toolkit refused a route that was right and the
    run ended with the refusal unread.

    Implemented as consecutive single applications, so each pass contributes its own co-reactants
    and co-products and the equation balances over all of them without anything here knowing that
    two esters consume two waters. Verified against the real balancer: balanced, charge-balanced,
    no differences.
    """

    DIACETATE = "CC(=O)OCC(COC(C)=O)NC(=O)OC(C)(C)C"   # two acetates on one Boc-protected backbone

    def test_one_line_takes_both_esters(self):
        out = apply(molecule=self.DIACETATE, operation={"kind": "named", "id": "ester-hydrolysis"},
                    site="every ester", carry="largest")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["appliedTimes"], 2)
        # The backbone continues and the Boc is untouched; both acetates leave.
        self.assertEqual(out["product"], "CC(C)(C)OC(=O)NC(CO)CO")
        self.assertEqual(out["coProducts"], ["CC(=O)O", "CC(=O)O"])
        # Two hydrolyses consume two waters. This is what makes the derived equation balance.
        self.assertEqual(out["coReactants"], ["O", "O"])

    def test_without_every_the_refusal_stands(self):
        """The ambiguity refusal must NOT be weakened: it is the guard against a silent guess, and
        `every` is an opt-in that says all of them, never a way to pick one."""
        out = apply(molecule=self.DIACETATE, operation={"kind": "named", "id": "ester-hydrolysis"},
                    site="ester", carry="largest")
        self.assertEqual(out["error"], "ambiguous-site")
        self.assertIn("2 places matching", out["message"])

    def test_a_single_place_is_unchanged_by_every(self):
        out = apply(molecule="CCOC(=O)c1ccccc1", operation={"kind": "named", "id": "ester-hydrolysis"},
                    site="every ester")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["product"], "O=C(O)c1ccccc1")
        self.assertEqual(out["coProducts"], ["CCO"])
        self.assertNotIn("appliedTimes", out)

    def test_a_phrase_that_matches_nothing_says_so(self):
        out = apply(molecule="CCO", operation={"kind": "named", "id": "ester-hydrolysis"},
                    site="every ester")
        self.assertIn(out["error"], ("absent-site", "no-match"))

    def test_it_fires_through_the_key_the_adapter_actually_sends(self):
        """The adapter sends `sites`, plural, as a list of objects. Reading only the singular `site`
        is why this feature never fired in the application while every test here passed: the tests
        called the engine with the shape the adapter does not use. Measured on chainP-24,
        2026-10-14 -- three of its four turns died on
        "'every tert-butyl ester' is not a site phrase this toolkit knows"."""
        out = route_program.handle({"op": "apply", "molecule": self.DIACETATE,
                                    "operation": {"kind": "named", "id": "ester-hydrolysis"},
                                    "sites": [{"kind": "phrase", "phrase": "every ester"}],
                                    "carry": "largest"})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["appliedTimes"], 2)
        self.assertEqual(out["coProducts"], ["CC(=O)O", "CC(=O)O"])

    def test_the_plural_key_still_refuses_an_ambiguous_phrase(self):
        """And the opt-in stays an opt-in on that key too."""
        out = route_program.handle({"op": "apply", "molecule": self.DIACETATE,
                                    "operation": {"kind": "named", "id": "ester-hydrolysis"},
                                    "sites": [{"kind": "phrase", "phrase": "ester"}],
                                    "carry": "largest"})
        self.assertEqual(out["error"], "ambiguous-site")

    def test_each_and_all_are_the_same_request(self):
        for word in ("all esters", "each ester"):
            with self.subTest(word):
                out = apply(molecule=self.DIACETATE, operation={"kind": "named", "id": "ester-hydrolysis"},
                            site=word, carry="largest")
                self.assertTrue(out.get("ok"), out)
                self.assertEqual(out["appliedTimes"], 2)


_SUPPORT = "#0"
_SUPPORT_ATOM = re.compile(r"\[#0[^\]]*\]")


def _support_loaders(rows):
    """Transforms that put a molecule ONTO the support, which the curated set must not contain.

    A bare support (`#0`, the dummy atom) on both sides is the release direction: the molecule is
    already anchored and the transformation breaks the bond to the resin. A `#0` in the products
    with none in the reactants is the loading direction, and a program cannot use it: its only way
    in is a monomer that is already anchored.
    """
    loaders = []
    for entry in rows:
        smarts = entry.get("smarts") if isinstance(entry, dict) else ""
        if not smarts or _SUPPORT not in smarts:
            continue
        left, _, right = smarts.partition(">>")
        if _SUPPORT in right and _SUPPORT not in left:
            loaders.append(entry)
    return loaders


class NoWayOntoABareSupport(unittest.TestCase):
    """SPPS-FIXES-2026-10-17 fix 2. A program-mode route cannot load a bare support: the curated set
    has no transformation that does it, so the only start is the monomer already anchored.

    This is the fact the prompt rule asserts, pinned here so the rule cannot outlive it. If a
    `resin-loading` transform is ever added, this class fails and the rule is rewritten in the same
    change rather than quietly becoming false.

    Measured: harness-runs/spps-02-ladder2-program-mode-thinking-none turns 1-3 (terminal, the same
    message three times), spps-04-ladder2-program-mode-thinking-high turn 0, and
    spps-10-ladder2-program-mode-thinking-high turn 0 all wrote `start(smiles="*O")` and then tried
    to couple the first monomer onto it.
    """

    SUPPORT = "*O"
    FMOC_ALA = "C[C@H](NC(=O)OCC1c2ccccc2-c2ccccc21)C(=O)O"

    def test_carrying_the_support_and_offering_the_acid_is_refused(self):
        """One of the two directions the model wrote. `ester-formation` wants the CARRIED molecule to
        be the acid, so carrying the support and offering the acid cannot match — and here the
        message is right about why.

        Measured at spps-02-ladder2-program-mode-thinking-none turn 1 (and 2 and 3, identical)."""
        out = named("ester-formation", self.SUPPORT, [self.FMOC_ALA])
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out["error"], "absent-site")
        self.assertIn("no carboxylic acid", out["message"])

    def test_carrying_the_acid_and_offering_the_support_is_refused_too(self):
        """The other direction, and the one that matters more: here the model had the chemistry
        RIGHT. The carried molecule is the acid and the support is offered as the alcohol, which is
        how the reaction actually goes. It still cannot run, because the alcohol half of the SMARTS
        is `[O;H1;X2][#6;X4]` — an oxygen on an sp3 CARBON — and the support oxygen hangs off the
        dummy atom instead.

        So the curated set cannot express resin loading in EITHER direction, which is what makes the
        anchored start the only way in rather than merely the tidier one.

        Measured at spps-04-ladder2-program-mode-thinking-high turn 0 and
        spps-10-ladder2-program-mode-thinking-high turn 0."""
        out = named("ester-formation", self.FMOC_ALA, [self.SUPPORT])
        self.assertFalse(out.get("ok"), out)
        self.assertEqual(out["error"], "no-match")
        # And since fix 6, the message says which half failed rather than blaming the carried
        # molecule's carboxylic acid, which was never the problem.
        self.assertIn("The carried molecule matches this transformation", out["message"])
        self.assertIn("*O", out["message"])

    def test_no_curated_transformation_puts_a_molecule_onto_a_support(self):
        """The whole table, read where the engine reads it -- not through `_transforms()`.

        This used to read `route_program._transforms()`, whose entries carry id, summary, site and
        siteSlots and no `smarts` at all. Every entry was skipped for having no dummy atom, the
        loop below never ran, and the assertion compared two empty lists no matter what the file
        said: a test of "no curated transformation loads the support" that no curated
        transformation could ever fail. Measured on this table: 70 rows, 6 carrying `#0`, 0 loaders.
        """
        rows = route_program._tables()["order"]
        self.assertGreater(len(rows), 40, "the whole curated table loaded, not a stub")
        carriers = {t["id"] for t in rows if _SUPPORT in (t.get("smarts") or "")}
        # Positive control: the rows this test exists for were actually examined. Without it a
        # `smarts` key that moves or disappears empties the loop and the test is vacuous again,
        # which is the defect this repairs. Named ids rather than a count, so curating a further
        # release transform does not turn this red for the wrong reason.
        self.assertIn("resin-cleavage", carriers)
        self.assertIn("resin-cleavage-amide", carriers)
        loaders = [t["id"] for t in _support_loaders(rows)]
        self.assertEqual(loaders, [], f"a curated transformation now loads a bare support: {loaders}")

    def test_the_support_loader_detector_fires_on_a_mutated_real_transform(self):
        """The negative control, on a real row rather than a convenient synthetic: drop the carried
        support from `resin-cleavage`'s reactant side, which is exactly what a resin-loading
        transform would look like, and the detector has to name it."""
        rows = [dict(t) for t in route_program._tables()["order"]]
        row = next(t for t in rows if t["id"] == "resin-cleavage")
        left, sep, right = row["smarts"].partition(">>")
        mutated = _SUPPORT_ATOM.sub("", left, count=1) + sep + right
        self.assertNotEqual(mutated, row["smarts"], "the reactant-side support was there to drop")
        row["smarts"] = mutated
        self.assertEqual([t["id"] for t in _support_loaders(rows)], ["resin-cleavage"])

    def test_the_anchored_start_this_leaves_as_the_only_way_in_does_work(self):
        """And the start the rule tells the model to write really runs, so the advice is sound."""
        out = named("fmoc-removal", "*OC(=O)[C@@H](C)NC(=O)OCC1c2ccccc2-c2ccccc21")
        self.assertTrue(out.get("ok"), out)


class WhichHalfFailedToMatch(unittest.TestCase):
    """SPPS-FIXES-2026-10-17 fix 6. A two-component transformation that cannot run must say WHICH
    half did not match. When the reagent is the bad half and the message blames the carried
    molecule's site, the model goes looking where there is nothing to find.

    Measured at harness-runs/spps-10-ladder2-program-mode-thinking-none, all four turns: line 17
    offered glycine with the fluorenylmethyl group on the CARBOXYL as an ester and the amine left
    free — not Fmoc-Gly-OH, so there was no acid to couple. The message said the transformation
    "does not apply at the free amine of the carried molecule", the amine was fine, and the model
    spent all three correction rounds adding `site=` qualifiers to a route that was otherwise
    correct.
    """

    # The chain's free N-terminus: matches `n-peptide-coupling` slot 0 perfectly.
    CHAIN = "*OC(=O)[C@@H](C)N"
    # What the model wrote. Fmoc on the wrong end: an ester of the acid, amine free.
    GLY_WRONG_END = "NCC(=O)OCC1c2ccccc2-c2ccccc21"
    # What it meant to write.
    GLY_RIGHT = "OC(=O)CNC(=O)OCC1c2ccccc2-c2ccccc21"

    def test_a_reagent_with_no_acid_is_named_as_the_half_that_failed(self):
        out = named("n-peptide-coupling", self.CHAIN, [self.GLY_WRONG_END])
        self.assertFalse(out.get("ok"), out)
        message = out["message"]
        # The reagent is named, so the model looks at the right half.
        self.assertIn(self.GLY_WRONG_END, message, message)
        # And the carried molecule is explicitly cleared, because that is where it went looking.
        self.assertNotIn("does not apply at the free amine of the carried molecule", message)

    def test_the_same_reagent_written_correctly_couples(self):
        """The control: with Fmoc on the nitrogen the line runs, so the diagnosis above points at
        the one thing that was actually wrong."""
        out = named("n-peptide-coupling", self.CHAIN, [self.GLY_RIGHT])
        self.assertTrue(out.get("ok"), out)

    def test_the_support_offered_as_an_alcohol_names_the_reagent_too(self):
        """The other measured case, from fix 2: at lengths 4 and 10 the model had the DIRECTION
        right — acid carried, support offered as the alcohol — and was told the transformation does
        not apply at its carboxylic acid, which it has. The half that failed is the support."""
        out = named("ester-formation", "C[C@H](NC(=O)OCC1c2ccccc2-c2ccccc21)C(=O)O", ["*O"])
        self.assertFalse(out.get("ok"), out)
        self.assertIn("*O", out["message"], out["message"])
        self.assertNotIn("does not apply at the carboxylic acid of the carried molecule", out["message"])

    def test_a_carried_molecule_that_really_is_wrong_still_says_so(self):
        """What must NOT change. Here the reagent is a fine acid and the carried molecule has no
        free amine, so blaming the carried molecule is correct and must stay."""
        out = named("n-peptide-coupling", "CCOC(=O)c1ccccc1", [self.GLY_RIGHT])
        self.assertFalse(out.get("ok"), out)
        self.assertNotIn(self.GLY_RIGHT, out["message"], out["message"])


class MarkNumbersStayInternal(unittest.TestCase):
    """SPPS-FIXES-2026-10-17 fix 7. A mark is an atom-map integer this toolkit issues. It is not
    stable between runs, it means nothing to the author, and it must never be the only thing a
    failure message says about WHERE it failed.

    Measured at harness-runs/spps-10-ladder2-program-mode-thinking-none: turns 1 and 2 reported
    "does not apply at the mark 914 of the carried molecule" and turn 3 "the mark 913" — the same
    route, a different number, after the author wrote `site=@last` and then `site=@M17`. The
    reference the author actually wrote is what the message has to name.
    """

    # An ester the mark can sit on, with a second one that keeps the phrase ambiguous.
    DIACETATE = "CC(=O)OCCOC(=O)CC"

    def test_a_resolved_handle_that_cannot_act_names_the_reference_not_the_number(self):
        """The measured shape: the mark IS on the molecule, so the site resolves, and the
        transformation then does not apply there. This is the path that printed "the mark 914"."""
        marked = named("primary-alcohol-oxidation", "COC(=O)c1ccc(CO)cc1", markAs=914)
        self.assertTrue(marked.get("ok"), marked)
        self.assertIn(914, marked["marks"], marked)
        out = apply(moleculeHandle=marked["productHandle"],
                    operation={"kind": "named", "id": "ester-hydrolysis"},
                    sites=[{"kind": "handle", "mark": 914, "label": "@M17"}])
        self.assertFalse(out.get("ok"), out)
        self.assertNotIn("914", out["message"], out["message"])
        self.assertIn("@M17", out["message"], out["message"])

    def test_a_mark_that_is_not_on_the_molecule_names_the_reference_too(self):
        out = apply(molecule="CCO", operation={"kind": "named", "id": "ester-hydrolysis"},
                    sites=[{"kind": "handle", "mark": 913, "label": "@last"}])
        self.assertFalse(out.get("ok"), out)
        self.assertNotIn("913", out["message"], out["message"])
        self.assertIn("@last", out["message"], out["message"])

    def test_without_a_label_the_mark_is_still_the_only_identifier(self):
        """A direct caller that sends no label still needs to know WHICH handle was missing, so the
        number stays on that path. It is not the author's path: the adapter always sends a label,
        and route-program-ops.test.mjs is what holds it to that."""
        out = apply(molecule="CCO", operation={"kind": "named", "id": "ester-hydrolysis"},
                    sites=[{"kind": "handle", "mark": 913}])
        self.assertFalse(out.get("ok"), out)
        self.assertIn("913", out["message"], out["message"])

    def test_a_phrase_site_is_unchanged(self):
        """What must NOT change: a phrase site still names the group, with no reference wording."""
        out = named("amide-hydrolysis", "CCOC(=O)c1ccccc1", site="ester")
        self.assertFalse(out.get("ok"), out)
        self.assertNotIn("@", out["message"], out["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
