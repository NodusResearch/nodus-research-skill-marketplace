"""An attachment label must not cost the molecule a hydrogen when `_read` clears it.

THE DEFECT, measured 2026-12-02. A monomer library writes an attachment point as a bracket atom
whose explicit hydrogen count EXCLUDES the bond the map number stands for. `K-Ac` is
`[CH2:3]C(=O)NCCCC[C@H]([NH2:1])[C:2](=O)O`: the acetyl carbon carries two hydrogens and one
neighbour, and the `:3` is the missing third bond. Read without care that atom becomes `[CH2]` -
a carbene. RDKit SANITISES IT HAPPILY, so nothing downstream reports a fault; the molecule is
simply one hydrogen light, and a route or a mass computed from it is wrong by 1.008 Da per label.

This is not hypothetical and not new. The same defect on the assembly side put fourteen compounds
exactly 1.008 Da under their printed mass and seven near 2.016 before `peptide_assemble._fragment`
grew the same repair. 29 rows of the monomer library are in this class: every bivalent linker
(`pBX`, `ene`, `ane`, `mDBX` and the rest), every single-label cap, and the acetyl residues.

WHY IT SURVIVED THE EARLIER FIX. `MARK_MIN` is 1, so a library label is indistinguishable from a
provenance mark, and a marked read reaches the branch that restores implicit hydrogens. That
branch cleared `noImplicit` but never cleared the RADICAL ELECTRONS, and RDKit recomputes the same
`[CH2]` from those. So the carbene appeared in BOTH modes, which is what these tests pin.

The repair is narrow on purpose: only atoms that carry a map number, and only where a radical is
what clearing it left behind. A provenance mark on a complete atom has no radical - `[OH:903]`,
`[CH3:901]`, `[NH2:1]`, and the carboxyl `[C:2](=O)O` all close at the right valence - so none of
them is altered, and the behaviour that a mark must not change a pattern is untouched.
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.join(os.path.dirname(HERE), "python")
sys.path.insert(0, PY)

from rdkit import Chem, RDLogger                                         # noqa: E402

RDLogger.DisableLog("rdApp.*")

import route_program                                                     # noqa: E402


def read(smiles, marked):
    mol, marks = route_program._read(smiles, marked)
    return mol, marks


def plain(mol):
    """The molecule as a canonical SMILES with every map number dropped."""
    rw = Chem.RWMol(mol)
    for atom in rw.GetAtoms():
        atom.SetAtomMapNum(0)
    return Chem.MolToSmiles(rw.GetMol())


def radicals(mol):
    return sum(a.GetNumRadicalElectrons() for a in mol.GetAtoms())


#: (what it is, the library SMILES, what it must read as once the labels are closed)
CASES = [
    ("K-Ac, R3 unused",
     "[CH2:3]C(=O)NCCCC[C@H]([NH2:1])[C:2](=O)O", "CC(=O)NCCCC[C@H](N)C(=O)O"),
    ("dLys_Ac, the D epimer",
     "[CH2:3]C(=O)NCCCC[C@@H]([NH2:1])[C:2](=O)O", "CC(=O)NCCCC[C@@H](N)C(=O)O"),
    ("OrnAc, one CH2 shorter",
     "[CH2:3]C(=O)NCC[C@H]([NH2:1])[C:2](=O)O", "CC(=O)NCC[C@H](N)C(=O)O"),
    ("pBX, a bivalent linker with BOTH arms open",
     "[CH2:1]C1=CC=C([CH2:2])C=C1", "Cc1ccc(C)cc1"),
    ("ane, the smallest linker",
     "[CH2:1][CH2:2]", "CC"),
    ("the acetyl cap",
     "C[C:1](=O)", "CC=O"),
    ("S5H, whose labels are already complete",
     "C=CCCC[C@H]([NH2:1])[C:2](=O)O", "C=CCCC[C@H](N)C(=O)O"),
]


class AttachmentLabelsCloseWithHydrogen(unittest.TestCase):
    def test_no_carbene_in_either_mode(self):
        for what, smiles, expected in CASES:
            for marked in (False, True):
                with self.subTest(what=what, marked=marked):
                    mol, _ = read(smiles, marked)
                    self.assertIsNotNone(mol, f"{what} did not read")
                    self.assertEqual(
                        radicals(mol), 0,
                        f"{what} (marked={marked}) left a radical: {Chem.MolToSmiles(mol)}")
                    self.assertEqual(
                        plain(mol), Chem.CanonSmiles(expected),
                        f"{what} (marked={marked}) did not close to the expected molecule")

    def test_the_hydrogen_is_actually_there(self):
        """The formula, not just the absence of a radical - this is a 1.008 Da defect."""
        from rdkit.Chem import rdMolDescriptors
        for marked in (False, True):
            mol, _ = read("[CH2:3]C(=O)NCCCC[C@H]([NH2:1])[C:2](=O)O", marked)
            self.assertEqual(rdMolDescriptors.CalcMolFormula(Chem.MolFromSmiles(plain(mol))),
                             "C8H16N2O3", f"marked={marked}")

    def test_a_marked_read_still_keeps_its_marks(self):
        """The repair must not cost the caller the provenance it asked for."""
        mol, marks = read("[CH2:3]C(=O)NCCCC[C@H]([NH2:1])[C:2](=O)O", True)
        self.assertEqual(sorted(marks.values()), [1, 2, 3])
        mol, marks = read("[CH2:3]C(=O)NCCCC[C@H]([NH2:1])[C:2](=O)O", False)
        self.assertEqual(marks, {}, "an unmarked read claims no provenance")

    def test_a_complete_atom_is_left_alone(self):
        """A provenance mark on an atom that needs nothing must read exactly as before.

        `[OH:903]` and `[CH3:901]` are the shapes the 2026-11-06 malonic-ester fix is about: they
        carry no radical, so the repair never reaches them and that fix still governs.
        """
        for smiles, expected in (("CC(=O)[OH:903]", "CC(=O)O"),
                                 ("[CH3:901]C(=O)O", "CC(=O)O"),
                                 ("c1cc[nH]c1", "c1cc[nH]c1")):
            for marked in (False, True):
                with self.subTest(smiles=smiles, marked=marked):
                    mol, _ = read(smiles, marked)
                    self.assertEqual(radicals(mol), 0)
                    self.assertEqual(plain(mol), Chem.CanonSmiles(expected))

    def test_a_genuine_radical_without_a_label_is_not_touched(self):
        """The repair is keyed on the map number, so real radical chemistry is untouched."""
        for marked in (False, True):
            mol, _ = read("[CH3]", marked)
            self.assertEqual(radicals(mol), 1,
                             "an unlabelled methyl radical must stay a radical")


if __name__ == "__main__":
    unittest.main()
