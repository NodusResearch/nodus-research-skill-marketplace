import { MAX_REACTION_CHARS } from './chemistryLimits';
import { MAX_CHEMICAL_NAME } from './chemistryIdentity';
import type { RouteAudit, RouteLinkAudit, RouteSpeciesSummary, RouteStepAudit, RouteTargetAudit } from './chemistryDocument';
import { BalanceUnchecked, balanceReaction } from './chemistryReaction';
import { splitReactionSmiles } from './chemistryReactionShared';
import { deliveredAtOpenCentres, inchiTargetMatcher, productMatchesTarget, stereoGraph, validateChemicalReferences, type StereoGraph } from './chemistryValidationCore';
import { bondLedger, skeletonChange, type SkeletonReport } from './chemistrySkeleton';
import { maxSpeciesPerStep, maxSpeciesTotal, maxSteps, type ChemistryCapBudget } from './chemistryLimits';

/** The read-only route checker. It never draws: it parses each step with RDKit and answers
 *  two questions the model cannot be trusted to answer about its own plan — is every
 *  equation balanced, and is the intermediate leaving one step the same molecule as the
 *  one entering the next. Identity is RDKit's canonical isomeric SMILES, so it is a string
 *  comparison, not a judgement about whether two drawings look alike. */

// Solid-phase peptide syntheses run to ~80 steps (a coupling and a deprotection per residue,
// e.g. tirzepatide's 39 residues, then cleavage); 96 keeps them checkable. Not a chemistry rule.
// Which is why it is now a FLOOR under a cap taken from the turn's context window rather than the
// cap itself: the figure above was sized for one target, and a longer one needs room without
// anybody picking a new constant for it.
const MAX_STEPS_FLOOR = 96;

/** How many steps one audit accepts this turn: the floor above, raised by the turn's context
 *  window and capped by the schema. Exported so the worker can refuse an over-long program BEFORE
 *  executing it, against the same number this function would otherwise throw at. Read from here
 *  rather than restated, so the intake refusal and the audit's own throw can never name different
 *  limits for the same turn. */
export const routeStepCeiling = (budget?: ChemistryCapBudget): number => Math.max(MAX_STEPS_FLOOR, maxSteps(budget));

// A backstop against pathological input, not a chemistry constraint. A named salt expands to
// its ions in the equation (`sodium dichromate` is three components), so a legitimate redox
// step can exceed a tight per-step limit; the application caps the author's labels per step
// and the whole route separately, and the subworker is killable and time-bounded.
const MAX_SPECIES_PER_STEP_FLOOR = 48;
const MAX_SPECIES_TOTAL_FLOOR = 1024;


/** Every species one audit has summarised, by the SMILES as written. A route names an intermediate
 *  on the step that makes it and the step that uses it, a reagent on many steps, and every label
 *  again for its name check: 289 summaries for 32 distinct species on a 20-step route, each a full
 *  RDKit pass. Each caller gets its own copy, because the audit writes coefficients and names onto
 *  the summary it is handed. */
type SummaryCache = Map<string, Promise<RouteSpeciesSummary>>;

async function summarize(input: string, cache?: SummaryCache): Promise<RouteSpeciesSummary> {
  let pending = cache?.get(input);
  if (!pending) {
    pending = summarizeOnce(input);
    cache?.set(input, pending);
  }
  return { ...(await pending) };
}

async function summarizeOnce(input: string): Promise<RouteSpeciesSummary> {
  try {
    const checked = await validateChemicalReferences({ references: [input], inspect: true, summaryOnly: true });
    if (!checked.inspection) throw new Error('RDKit produced no inspection summary.');
    return { input, ...checked.inspection };
  } catch (error) {
    // Name the species: "Step 2: RDKit rejected the molecular graph" leaves the author
    // guessing which of up to twelve strings was wrong.
    const detail = error instanceof Error ? error.message : 'Chemical validation failed.';
    throw new Error(`"${input}" — ${detail}`);
  }
}

/** Small species a route routinely makes in one step and uses in another without them being
 *  the route's intermediate: CO2, CO, and the C1/C2 alcohols, alkoxides, acetic acid and
 *  acetate. Canonical isomeric SMILES, as RDKit writes them. */
const COMMODITY_CARBON = new Set(['O=C=O', '[C-]#[O+]', 'CO', 'CCO', 'C[O-]', 'CC[O-]', 'CC(=O)O', 'CC(=O)[O-]']);

/** Whether a species can carry the route from one step to another. Water, hydrogen halides,
 *  ammonia and the ions of a salt appear on both sides of many steps; linking steps through
 *  them made a route with a missing step look connected ("carried H2O", "carried Na"). A
 *  carrier therefore contains carbon and is not a commodity solvent or byproduct. */
const canCarry = (species: RouteSpeciesSummary): boolean =>
  Object.keys(species.composition).some(key => key.startsWith('6:')) && !COMMODITY_CARBON.has(species.canonicalSmiles);

const splitField = (field: string): string[] => field.split('.').map(entry => entry.trim()).filter(Boolean);

async function summarizeField(field: string, cache?: SummaryCache): Promise<RouteSpeciesSummary[]> {
  const out: RouteSpeciesSummary[] = [];
  for (const smiles of splitField(field)) out.push(await summarize(smiles, cache));
  return out;
}

/** One side's species, grouped as the AUTHOR declared them rather than as the reaction string
 *  happens to be punctuated.
 *
 *  A reaction SMILES separates components with `.` and cannot say which of them belong to one
 *  species, so a salt the author declared once — `[Mg+2].[Br-].[OH-]` — arrives as three
 *  independent species, and each one is a free coefficient for the solver. That freedom lets a
 *  wrong equation balance: a hydrolysis one hydrogen short came back balanced by taking two of
 *  the organometallic and one water, at 2/1/2/2/2/1, when the author's own equation was 1:1 and
 *  simply had oxide where it needed hydroxide. The arithmetic was right and the chemistry was
 *  not, which is the worst way for a check to be wrong.
 *
 *  The boundary is not lost, only absent from the string: `labels` carries each declared species
 *  with its own SMILES. So each label claims its fragments from the side's pool and becomes ONE
 *  species with ONE coefficient. A fragment no label claims stays a species of its own, which is
 *  what happens for every route that sends no labels, so nothing changes for them. */
async function summarizeFieldGrouped(field: string, declared: string[], cache?: SummaryCache): Promise<RouteSpeciesSummary[]> {
  const tokens = splitField(field);
  if (!declared.length) return summarizeField(field, cache);
  const unclaimed = tokens.map((token) => ({ token, taken: false }));
  const claim = (fragment: string): boolean => {
    const slot = unclaimed.find((entry) => !entry.taken && entry.token === fragment);
    if (!slot) return false;
    slot.taken = true;
    return true;
  };
  const grouped: Array<{ position: number; smiles: string }> = [];
  for (const smiles of declared) {
    const fragments = smiles.split('.').map((part) => part.trim()).filter(Boolean);
    if (fragments.length < 2) continue;        // a single-fragment species is already one species
    const first = unclaimed.findIndex((entry) => !entry.taken && entry.token === fragments[0]);
    if (first < 0) continue;
    // All of a declared species' fragments must be present, or the grouping would silently drop
    // atoms. A partial match leaves every fragment where it was.
    const snapshot = unclaimed.map((entry) => entry.taken);
    if (fragments.every((fragment) => claim(fragment))) grouped.push({ position: first, smiles });
    else unclaimed.forEach((entry, index) => { entry.taken = snapshot[index]; });
  }
  if (!grouped.length) return summarizeField(field, cache);
  // Keep document order: a grouped species sits where its first fragment was.
  const entries = [
    ...grouped.map((entry) => ({ position: entry.position, smiles: entry.smiles })),
    ...unclaimed.map((entry, index) => (entry.taken ? null : { position: index, smiles: entry.token }))
      .filter((entry): entry is { position: number; smiles: string } => entry !== null),
  ].sort((a, b) => a.position - b.position);
  const out: RouteSpeciesSummary[] = [];
  for (const entry of entries) out.push(await summarize(entry.smiles, cache));
  return out;
}

/** The name the author gave a species on this step, found by the structure it was written beside.
 *  Matched by position it named the wrong species whenever the labels were not in the order of the
 *  reaction string, or one species had no label: a step told the author that the acid it esterified
 *  was "a condition" because the catalyst's label came first. A grouped salt's summary carries the
 *  declared SMILES as its input, so it matches its label too. */
type SpeciesNamer = (entry: RouteSpeciesSummary) => string | undefined;

function namerFor(labels: Array<RouteLabelInput | null | undefined>): SpeciesNamer {
  const byStructure = new Map<string, string>();
  for (const label of labels) {
    if (!label || typeof label.smiles !== 'string' || typeof label.name !== 'string' || !label.name.trim()) continue;
    if (!byStructure.has(label.smiles.trim())) byStructure.set(label.smiles.trim(), label.name.trim());
  }
  return (entry) => entry.name ?? byStructure.get(entry.input.trim());
}

/** The SMILES of every species the author declared for one role on one step, in order. */

function declaredFor(labels: Array<RouteLabelInput | null | undefined>, role: 'reactant' | 'agent' | 'product'): string[] {
  return labels
    .filter((label): label is RouteLabelInput => Boolean(label) && label!.role === role && typeof label!.smiles === 'string' && label!.smiles.trim().length > 0)
    .map((label) => label.smiles!.trim());
}

/** Sum a side's composition and charge. Agents are never passed here: a catalyst is
 *  recovered and a solvent is not consumed, so neither belongs in a balance. */
function sumSide(species: RouteSpeciesSummary[]): { composition: Record<string, number>; charge: number } {
  const composition: Record<string, number> = {};
  let charge = 0;
  for (const entry of species) {
    for (const [key, count] of Object.entries(entry.composition)) composition[key] = (composition[key] ?? 0) + count;
    charge += entry.charge;
  }
  return { composition, charge };
}

/** A stereocentre a step neither makes nor breaks must come out the way it went in.
 *
 *  This is the one error class atom balance cannot reach. An epimer has identical atom counts, so
 *  the equation balances; it carries over as the same declared structure, so continuity holds; and
 *  the right bonds form, so the skeleton ledger is satisfied. A route can therefore be balanced,
 *  continuous, skeleton-clean and end on an exact match to the requested target while passing
 *  through a compound that cannot give it.
 *
 *  Compared centre by centre, not by CIP letter. The letters were compared as a multiset, which is
 *  only sound while no branch at the centre changes rank, and a step that changes a group two bonds
 *  away does change it: a bromide displaced by cyanide next to a phenyl-bearing centre keeps its
 *  configuration and flips its letter (CH2Br outranks phenyl, CH2CN does not), so a correct step was
 *  refused — and the same step with the centre really inverted kept its letter and passed. Here each
 *  centre on the left is matched to one on the right through its branches: a branch the step leaves
 *  alone looks the same from the centre on both sides, a hydrogen is a hydrogen, and the one branch
 *  the step rewrites is the one left over. With every neighbour placed, RDKit's own chiral tags say
 *  whether the arrangement survived. A centre whose branches cannot be told apart is not judged. */
const BRANCH_DEPTH = 6;

/** A label for the branch that starts at `atom` and leads away from `from`, unfolded `depth` bonds:
 *  equal labels mean the branch looks the same from the centre that far out. */
function branchLabels(graph: StereoGraph): (atom: number, from: number, depth: number) => string {
  const memo = new Map<string, string>();
  const label = (atom: number, from: number, depth: number): string => {
    const key = `${atom}:${from}:${depth}`;
    const known = memo.get(key);
    if (known !== undefined) return known;
    const { z, charge, hydrogens } = graph.atoms[atom];
    const own = `${z}/${charge}/${hydrogens}/${graph.neighbours[atom].length}`;
    const value = depth === 0 ? own : `${own}(${graph.neighbours[atom]
      .filter((next) => next.atom !== from)
      .map((next) => `${next.order}${label(next.atom, atom, depth - 1)}`).sort().join(',')})`;
    memo.set(key, value);
    return value;
  };
  return label;
}

/** Each neighbour of centre `a` placed among the neighbours of centre `b` (-1 stands for the implicit
 *  hydrogens), with how far out the placed branches agree; null when the placement is ambiguous. */
function placeNeighbours(left: StereoGraph, a: number, right: StereoGraph, b: number): { order: number[]; agreement: number } | null {
  const leftLabel = branchLabels(left), rightLabel = branchLabels(right);
  const around = (graph: StereoGraph, centre: number) => [...graph.neighbours[centre].map((entry) => entry.atom), ...Array.from({ length: graph.atoms[centre].hydrogens }, () => -1)];
  const from = around(left, a), to = around(right, b);
  if (from.length !== to.length || from.filter((atom) => atom === -1).length > 1) return null;
  const depthOf = (x: number, y: number): number => {
    if (x === -1 || y === -1) return x === y ? BRANCH_DEPTH + 1 : -1;
    let depth = -1;
    while (depth < BRANCH_DEPTH && leftLabel(x, a, depth + 1) === rightLabel(y, b, depth + 1)) depth += 1;
    return depth;
  };
  const placed = new Array<number>(from.length).fill(-2);
  const taken = new Set<number>();
  let agreement = 0;
  // Branches the step leaves alone agree at least two bonds out, and must agree with exactly one
  // branch on the other side: a tie between two is a symmetry this cannot settle.
  for (let i = 0; i < from.length; i += 1) {
    const depths = to.map((y) => depthOf(from[i], y));
    const best = Math.max(...depths);
    if (best < 2 || depths.filter((depth) => depth === best).length !== 1) continue;
    const j = depths.indexOf(best);
    if (taken.has(j)) return null;
    placed[i] = j;
    taken.add(j);
    agreement += 1;
  }
  const leftOver = placed.map((value, i) => (value === -2 ? i : -1)).filter((i) => i >= 0);
  const free = to.map((_, j) => j).filter((j) => !taken.has(j));
  // The branch the step rewrote is the one left over, and it must still start with the same element
  // (its hydrogens may change: an ester reduced to the alcohol).
  if (leftOver.length > 1 || leftOver.length !== free.length) return null;
  if (leftOver.length === 1) {
    const [x, y] = [from[leftOver[0]], to[free[0]]];
    if ((x === -1) !== (y === -1) || (x !== -1 && left.atoms[x].z !== right.atoms[y].z)) return null;
    placed[leftOver[0]] = free[0];
  }
  return { order: placed, agreement };
}

/** Whether a permutation is odd. */
function oddPermutation(order: number[]): boolean {
  const seen = new Array<boolean>(order.length).fill(false);
  let odd = false;
  for (let start = 0; start < order.length; start += 1) {
    if (seen[start]) continue;
    let length = 0;
    for (let at = start; !seen[at]; at = order[at]) { seen[at] = true; length += 1; }
    if (length % 2 === 0) odd = !odd;
  }
  return odd;
}

async function invertedConfiguration(reactants: RouteSpeciesSummary[], products: RouteSpeciesSummary[], nameOf: SpeciesNamer = (entry) => entry.name): Promise<string> {
  const centred = async (list: RouteSpeciesSummary[]) => (await Promise.all(list
    .filter((entry) => (entry.cipTags ?? []).length > 0)
    .map(async (entry) => ({ entry, graph: await stereoGraph(entry.input) }))))
    .filter((item): item is { entry: RouteSpeciesSummary; graph: StereoGraph } => item.graph !== null);
  const left = await centred(reactants), right = await centred(products);
  if (!left.length || !right.length) return '';
  const centres = (graph: StereoGraph) => graph.tags.map((tag, atom) => (tag ? atom : -1)).filter((atom) => atom >= 0);
  const used = new Set<string>();
  const found: string[] = [];
  const unplaced: string[] = [];
  for (const source of left) {
    for (const a of centres(source.graph)) {
      // The one centre on the right this one became: most branches agreeing, and no tie.
      let best: { product: (typeof right)[number]; b: number; order: number[]; agreement: number } | null = null;
      let tied = false;
      let desulfurized = false;
      for (const product of right) {
        for (const b of centres(product.graph)) {
          if (used.has(`${right.indexOf(product)}:${b}`)) continue;
          const atomA = source.graph.atoms[a], atomB = product.graph.atoms[b];
          if (atomA.z !== atomB.z || atomA.hydrogens !== atomB.hydrogens) continue;
          if (cysToAlaCentre(source.graph, a, product.graph, b)
              || nAcylatedCentre(source.graph, a, product.graph, b)) {
            used.add(`${right.indexOf(product)}:${b}`);
            desulfurized = true;
            break;
          }
          const placement = placeNeighbours(source.graph, a, product.graph, b);
          if (!placement || placement.agreement < 2) continue;
          if (!best || placement.agreement > best.agreement) { best = { product, b, ...placement }; tied = false; }
          else if (placement.agreement === best.agreement) tied = true;
        }
      }
      if (desulfurized) continue;
      if (!best || tied) { unplaced.push(source.graph.cip.get(a) ?? '?'); continue; }
      used.add(`${right.indexOf(best.product)}:${best.b}`);
      // The tags are relative to each atom's neighbour order, so the arrangement survived when the
      // tags agree and the placement is an even permutation, or disagree and it is odd.
      const kept = (source.graph.tags[a] === best.product.graph.tags[best.b]) === !oddPermutation(best.order);
      if (kept) continue;
      const name = (entry: RouteSpeciesSummary) => nameOf(entry) ?? entry.formula;
      found.push(`atom ${a} of ${name(source.entry)} ${source.graph.cip.get(a) ?? ''} comes out as atom ${best.b} of ${name(best.product.entry)} ${best.product.graph.cip.get(best.b) ?? ''} with the opposite configuration`.replace(/ {2,}/g, ' '));
    }
  }
  // A centre whose branches are alike (the ring carbon opposite a bridge) cannot be placed. Those
  // are still compared by letter, among themselves only, as the whole step used to be: a matched
  // centre's letter no longer takes part, so a rank change at a placed centre cannot trip it.
  const unmatched = right.flatMap((product, p) => centres(product.graph).filter((b) => !used.has(`${p}:${b}`)).map((b) => product.graph.cip.get(b) ?? '?'));
  // A lowercase descriptor is a PSEUDO-ASYMMETRIC centre: CIP could only rank its branches by
  // using the rest of the molecule's symmetry. So the letters are comparable across a step only
  // while that symmetry holds on both sides — and the case says whether it did. Lowercase on one
  // side against uppercase on the other means the ranking basis itself changed, which a remote
  // edit does without any bond at the centre moving.
  //
  // Measured 2026-10-12 on a decalin-2,7-dione monoketalisation, verified with RDKit:
  //   O=C1CC[C@H]2CCC(=O)C[C@H]2C1       -> (s), (s)   C2-symmetric, both centres pseudo
  //   O=C1CC[C@H]2CCC3(C[C@H]2C1)OCCCO3  -> (S), (R)   one ketone ketalised, symmetry gone
  // Nothing at either centre was touched. The step was refused for three fix rounds; one model
  // gave up and another escaped by DELETING the cis ring fusion, which the route then passed
  // without — and that fusion is why the later ring closure is geometrically possible.
  //
  // The case COUNT is what is compared, not merely the presence of a lowercase label, because an
  // epimer at a pseudo-asymmetric centre is real and is caught only here: (r) -> (s) keeps one
  // lowercase label on each side and must still be refused.
  //
  // The descriptor is carried parenthesised, "(s)", so the case is read from its letters; "?"
  // (no descriptor) has none and counts as neither.
  const pseudo = (tags: string[]) => tags.filter((tag) => {
    const letters = tag.replace(/[^A-Za-z]/g, '');
    return letters.length > 0 && letters === letters.toLowerCase();
  }).length;
  const rankingBasisMoved = pseudo(unplaced) !== pseudo(unmatched);
  if (!found.length && !rankingBasisMoved && unplaced.length && unplaced.length === unmatched.length && [...unplaced].sort().join(',') !== [...unmatched].sort().join(',')) {
    found.push(`its reactants carry ${[...unplaced].sort().join(', ')} at centres that could not be matched one to one, and its products ${[...unmatched].sort().join(', ')}`);
  }
  if (!found.length) return '';
  return `This step inverts a stereocentre: ${found.join('; ')}. Atom indices count from zero in the SMILES as written. A coupling, a deprotection or a cleavage does not change configuration, so either a declared structure has the wrong configuration at that centre — give the product the configuration its reactant carries — or, if an inversion is genuinely intended, say in this step's own prose which centre inverts and why.`;
}

/** Whether the step's products are, as a multiset, exactly its reactants.
 *
 *  Deliberately NOT part of stepBalance: that function is also called speculatively — to ask
 *  what a species would do on the other side, or whether refiling a reactant as an agent would
 *  close the equation — and those hypotheticals must keep answering the arithmetic question
 *  alone. This is a chemistry objection, so it sits with the other chemistry refusals, after
 *  the arithmetic verdict has been taken. */
function transformsNothing(reactants: RouteSpeciesSummary[], products: RouteSpeciesSummary[]): boolean {
  if (reactants.length !== products.length) return false;
  const multiset = (list: RouteSpeciesSummary[]) => list.map(entry => entry.canonicalSmiles).sort().join('.');
  return multiset(reactants) === multiset(products);
}

/** Whether the declared species admit a balanced equation, solved exactly as the drawing
 *  path solves it. Coefficients cannot be written inside a reaction SMILES, so a species
 *  list that balances only at 2:3:2:2 is balanced, not refused. Agents take no part. */
function stepBalance(reactants: RouteSpeciesSummary[], agents: RouteSpeciesSummary[], products: RouteSpeciesSummary[]): { balanced: boolean; unchecked?: boolean; chargeBalanced: boolean; differences: string[]; coefficients: number[] | null } {
  const chargeBalanced = sumSide(reactants).charge === sumSide(products).charge;
  const ordered = [...reactants, ...agents, ...products];
  const roles = [
    ...reactants.map(() => 'reactant' as const),
    ...agents.map(() => 'agent' as const),
    ...products.map(() => 'product' as const),
  ];
  const compositions = ordered.map(entry => ({ atoms: entry.composition, charge: entry.charge }));
  try {
    const coefficients = balanceReaction(compositions, roles, ordered.map(() => 1));
    return { balanced: true, chargeBalanced, differences: [], coefficients };
  } catch (error) {
    // Unchecked keeps its single action: no hint about an Agent that would add a species.
    if (error instanceof BalanceUnchecked) return { balanced: false, unchecked: true, chargeBalanced, differences: [error.message], coefficients: null };
    const message = error instanceof Error ? error.message : 'The species cannot be balanced.';
    return { balanced: false, chargeBalanced, differences: [message + agentMisplacementHint(reactants, agents, products)], coefficients: null };
  }
}

/** The sentence naming a single species listed on the wrong side, when moving it across
 *  balances the step; empty otherwise. A species on both sides is left alone. */
function sideFlipThatBalances(reactants: RouteSpeciesSummary[], agents: RouteSpeciesSummary[], products: RouteSpeciesSummary[], nameOf: SpeciesNamer = () => undefined): string {
  const same = (a: RouteSpeciesSummary, b: RouteSpeciesSummary) => a.canonicalSmiles === b.canonicalSmiles;
  const tryMove = (from: RouteSpeciesSummary[], to: RouteSpeciesSummary[], position: number, toProducts: boolean): string => {
    const species = from[position];
    if (to.some(entry => same(entry, species)) || from.length < 2) return '';
    const nextFrom = from.filter((_, i) => i !== position);
    const nextTo = [...to, species];
    const result = toProducts ? stepBalance(nextFrom, agents, nextTo) : stepBalance(nextTo, agents, nextFrom);
    if (!result.balanced || !result.coefficients) return '';
    const ordered = toProducts ? [...nextFrom, ...agents, ...nextTo] : [...nextTo, ...agents, ...nextFrom];
    const count = result.coefficients[ordered.indexOf(species)];
    const label = authorLabel(species, nameOf);
    return toProducts
      ? `"${label}" is listed as a reactant, but the step forms it: list it under Byproducts (${count} ${label}).`
      : `"${label}" is listed on the product side, but the step consumes it: list it under Reactants (${count} ${label}).`;
  };
  for (let i = 0; i < reactants.length; i++) { const hint = tryMove(reactants, products, i, true); if (hint) return hint; }
  for (let i = 0; i < products.length; i++) { const hint = tryMove(products, reactants, i, false); if (hint) return hint; }
  return '';
}

/** The sentence naming an Agent that the step also forms or also consumes, when listing it on
 *  that side too balances the step: a solvent the reaction makes (ethanol from sodium ethoxide in
 *  ethanol, water in an aqueous oxidation) or a "catalyst" that is really used up. The agent keeps
 *  its place as the solvent; the step only lacks it as a byproduct or reactant. Empty otherwise. */
function agentRoleThatBalances(reactants: RouteSpeciesSummary[], agents: RouteSpeciesSummary[], products: RouteSpeciesSummary[], nameOf: SpeciesNamer = () => undefined): string {
  for (let i = 0; i < agents.length; i++) {
    const species = agents[i];
    const others = agents.filter((_, position) => position !== i);
    const label = authorLabel(species, nameOf);
    const formed = stepBalance(reactants, others, [...products, species]);
    if (formed.balanced && formed.coefficients) {
      const count = formed.coefficients[reactants.length + others.length + products.length];
      return `"${label}" is listed under Agents, and the step also forms it: keep it under Agents if it is the solvent, and also list it under Byproducts (${count} ${label}).`;
    }
    const consumed = stepBalance([...reactants, species], others, products);
    if (consumed.balanced && consumed.coefficients) {
      const count = consumed.coefficients[reactants.length];
      return `"${label}" is listed under Agents, but the step consumes it: list it under Reactants (${count} ${label}).`;
    }
  }
  return '';
}

/** The reactant-side species (one, else a pair) that, filed as agents, let the step balance.
 *  Only an idle species can go: at least one reactant must remain. */
function agentsThatBalance(reactants: RouteSpeciesSummary[], agents: RouteSpeciesSummary[], products: RouteSpeciesSummary[]): number[] | null {
  const tries: number[][] = reactants.map((_, position) => [position]);
  for (let a = 0; a < reactants.length; a++) for (let b = a + 1; b < reactants.length; b++) tries.push([a, b]);
  for (const moved of tries) {
    if (moved.length >= reactants.length) continue;
    const kept = reactants.filter((_, position) => !moved.includes(position));
    if (stepBalance(kept, [...agents, ...moved.map(position => reactants[position])], products).balanced) return moved;
  }
  return null;
}

/** When a step will not balance, whether a species listed under Agents is the cause. The usual
 *  case is a consumed species mislabelled as a catalyst: a "citric acid catalyst" that is really
 *  decarboxylated and consumed. Name it only when adding whole copies of it to the reactant side
 *  balances the step EXACTLY.
 *
 *  The old test was "this Agent contains some element the reactants are short of", which named
 *  the wrong species on any large step: a solvent contains C, H, N and O, so it was blamed for a
 *  shortfall it could not explain, and the advice to move it to Reactants was wrong chemistry.
 *  When no Agent can account for the shortfall, that is itself the finding — the declared
 *  products or byproducts are incomplete — so say that instead of implicating a condition. */
function agentMisplacementHint(reactants: RouteSpeciesSummary[], agents: RouteSpeciesSummary[], products: RouteSpeciesSummary[]): string {
  if (!agents.length) return '';
  const keys = new Set<string>();
  for (const entry of [...reactants, ...products, ...agents]) for (const key of Object.keys(entry.composition)) keys.add(key);
  const total = (list: RouteSpeciesSummary[], key: string): number => list.reduce((sum, entry) => sum + (entry.composition[key] ?? 0), 0);
  const deficit = new Map<string, number>();
  for (const key of keys) {
    const diff = total(products, key) - total(reactants, key);
    if (diff !== 0) deficit.set(key, diff);
  }
  if (![...deficit.values()].some((value) => value > 0)) return '';
  const closesExactly = (agent: RouteSpeciesSummary, copies: number): boolean =>
    [...keys].every((key) => total(reactants, key) + copies * (agent.composition[key] ?? 0) === total(products, key));
  for (const agent of agents) {
    // The copy count is fixed by any one deficient element the agent carries; the rest must agree.
    const anchor = [...deficit].find(([key, diff]) => diff > 0 && (agent.composition[key] ?? 0) > 0);
    if (!anchor) continue;
    const copies = anchor[1] / (agent.composition[anchor[0]] ?? 1);
    if (!Number.isInteger(copies) || copies < 1 || !closesExactly(agent, copies)) continue;
    const label = agent.formula || agent.canonicalSmiles;
    return ` "${label}" is listed under Agents, and adding ${copies === 1 ? 'it' : `${copies} copies of it`} to the reactants balances the step exactly: an Agent takes no part in the balance, so list it under Reactants (${copies} ${label}) if it is actually consumed.`;
  }
  // No Agent closes the balance. One may still be a consumed species, so it is still named —
  // but the instruction is conditional now, and the likelier fault is said out loud. Blaming a
  // solvent outright is how a large step with incomplete byproducts came back advising that the
  // reaction medium be moved to Reactants.
  const carriers = agents.filter((agent) => [...deficit].some(([key, diff]) => diff > 0 && (agent.composition[key] ?? 0) > 0));
  if (!carriers.length) return '';
  const labels = carriers.map((agent) => agent.formula || agent.canonicalSmiles).join(', ');
  return ` ${labels} ${carriers.length > 1 ? 'are' : 'is'} listed under Agents, but the reactants are missing atoms that species contains. Move it to Reactants only if it is actually consumed: adding it does not balance the step either, so the declared products or byproducts are probably incomplete.`;
}

/** A bare multiply-charged monatomic anion: free oxide, nitride, sulfide. These are not species a
 *  solution-phase route consumes or releases — the author means the salt, the hydroxide or the
 *  acid — and each one that reaches the equation is a free coefficient for the solver, because a
 *  species declared as one salt arrives as several independent fragments.
 *
 *  That freedom lets a wrong equation balance. CH3MgBr + H2O -> CH4 + Mg(2+) + Br(-) + O(2-) is
 *  one hydrogen short as written, and the solver rescues it at 2:1 by taking two of the metal
 *  species and one water. The hydroxide form of the same step balances at unit coefficients,
 *  which is the answer the author wanted. Naming the species is the fix; the solver cannot tell
 *  which of several arithmetic answers is the chemistry. */
function freeMultiplyChargedAnion(species: RouteSpeciesSummary): string | null {
  const smiles = species.canonicalSmiles.trim();
  const match = /^\[([A-Z][a-z]?)(?:H0)?((?:-{2,})|(?:-[2-9]))\]$/.exec(smiles);
  if (!match) return null;
  // Only the non-metals a route would otherwise have named as part of a salt or an acid.
  return ['O', 'N', 'S', 'P', 'C'].includes(match[1]) ? smiles : null;
}

/** The diatomic form of an element written as a lone atom, or null when the species is not one.
 *
 *  An inert atmosphere written `[N]` is atomic nitrogen: a species that does not exist in a flask,
 *  where the prose beside it says the diatomic gas. It reached a report as "nitrogen (N)" and
 *  passed, because it had been filed under Agents and an Agent never enters the balance — so
 *  nothing compared it with anything. Found by two independent reviewers reading the same answer.
 *
 *  Only the elements whose free form is unambiguous, so the correction is a single edit rather
 *  than a judgement. Sulfur and phosphorus are left out: their free forms are rings and cages
 *  whose formula depends on the allotrope, and an author writing `[S]` may have meant something
 *  the package should not guess at. */
const DIATOMIC_FORM: Record<string, string> = { H: '[H][H]', N: 'N#N', O: 'O=O', F: 'FF', Cl: 'ClCl', Br: 'BrBr', I: 'II' };

function loneAtomOfDiatomicElement(species: RouteSpeciesSummary): { written: string; correct: string } | null {
  const match = /^\[([A-Z][a-z]?)(?:H0)?\]$/.exec(species.canonicalSmiles.trim());
  const correct = match ? DIATOMIC_FORM[match[1]] : undefined;
  return correct ? { written: species.canonicalSmiles.trim(), correct } : null;
}

/** A bound on the packing search and on the copies it will consider, so a pathological step
 *  degrades to "unchecked" rather than stalling the killable subworker. */
const PACKING_BUDGET = 20000;

const speciesLabel = (entry: RouteSpeciesSummary): string => entry.formula || entry.canonicalSmiles;

/** A species as the author wrote it — their name, with the formula beside it — or the formula alone
 *  when the step carried no name for it. */
const authorLabel = (entry: RouteSpeciesSummary, nameOf: SpeciesNamer): string => {
  const name = nameOf(entry);
  return name ? `${name} (${speciesLabel(entry)})` : speciesLabel(entry);
};

/** The per-molecule capacity a simple necessary condition exposes: for the largest product
 *  size that is short, how many such molecules are needed and how many substrate molecules can
 *  each supply one. This localises the refusal to the over-produced product. */
function packingBottleneck(bins: number[], items: number[]): { size: number; needed: number; capacity: number } | null {
  for (const size of [...new Set(items)].sort((a, b) => b - a)) {
    const needed = items.filter((item) => item === size).length;
    const capacity = bins.reduce((sum, bin) => sum + Math.floor(bin / size), 0);
    if (needed > capacity) return { size, needed, capacity };
  }
  return null;
}

/** A fraction `n/d` reduced, or the whole number. */
function formatFraction(numerator: number, denominator: number): string {
  const gcd = (a: number, b: number): number => (b ? gcd(b, a % b) : a);
  const divisor = gcd(numerator, denominator) || 1;
  const n = numerator / divisor, d = denominator / divisor;
  return d === 1 ? `${n}` : `${n}/${d}`;
}

/** A molecule cannot be assembled from fragments of more than one substrate: every product
 *  molecule's carbons come from a single substrate molecule. Carbon packing tests that
 *  directly — bins are the substrate molecules (capacity = their carbon count), items are the
 *  product molecules (size = their carbon count, each item wholly in one bin), and a substrate
 *  may host several products, which is fragmentation. A product larger than every substrate is
 *  a multi-component coupling, which this does not model, so the step is left unchecked rather
 *  than refused; and the test is symmetry-blind, so any assignment of equal carbons is fine. */
/** Three outcomes, not two, and the distinction matters. 'n/a' means the shape is outside what
 *  packing models — most of all a convergent coupling, where a product legitimately carries more
 *  carbon than any single substrate. That is every coupling in a stepwise assembly, so saying
 *  "unchecked" for it would bury the real case in noise. `unchecked` means the search GAVE UP,
 *  which the author should hear about. */
function checkPerMoleculePacking(step: RouteStepAudit): { ok: true } | { ok: false; reason: string } | 'n/a' | { unchecked: string } {
  const carbonOf = (entry: RouteSpeciesSummary): number => entry.composition['6:0'] ?? 0;
  const substrates = step.reactants.filter((entry) => carbonOf(entry) > 0);
  const products = step.products.filter((entry) => carbonOf(entry) > 0);
  const maxBin = substrates.reduce((max, entry) => Math.max(max, carbonOf(entry)), 0);
  if (!maxBin || !products.length) return 'n/a';
  for (const product of products) if (carbonOf(product) > maxBin) return 'n/a'; // a convergent coupling: not modelled
  const bins: number[] = [];
  for (const reactant of substrates) for (let i = 0; i < (reactant.coefficient ?? 1); i += 1) bins.push(carbonOf(reactant));
  const items: number[] = [];
  for (const product of products) for (let i = 0; i < (product.coefficient ?? 1); i += 1) items.push(carbonOf(product));
  if (!bins.length || !items.length) return 'n/a';
  if (bins.length + items.length > PACKING_BUDGET) return { unchecked: `too many fragments to pack (${bins.length + items.length} against a budget of ${PACKING_BUDGET})` };
  items.sort((a, b) => b - a);
  let visited = 0;
  const fit = (index: number): boolean => {
    if (index >= items.length) return true;
    if ((visited += 1) > PACKING_BUDGET) throw new Error('packing budget');
    const size = items[index];
    const tried = new Set<number>();
    for (let bin = 0; bin < bins.length; bin += 1) {
      if (bins[bin] < size || tried.has(bins[bin])) continue;
      tried.add(bins[bin]);
      bins[bin] -= size;
      if (fit(index + 1)) return true;
      bins[bin] += size;
    }
    return false;
  };
  let packed: boolean;
  try { packed = fit(0); } catch { return { unchecked: `the packing search exceeded its budget of ${PACKING_BUDGET} candidate tests` }; }
  if (packed) return { ok: true };

  // Packing assigns each product to one substrate, which is only valid for a fragmentation of a
  // SINGLE molecule. With two or more substrate molecules the step may be a convergent coupling
  // whose product draws carbon from more than one substrate — a Wittig forms stilbene from the
  // phosphonium's benzyl and the aldehyde while the phosphonium also sheds triphenylphosphine
  // oxide; an aldol, a Claisen or a Grignard addition are the same shape. The single-substrate
  // model cannot represent that, so it must not refuse it; atom and charge balance still apply.
  // Two or more distinct carbon-bearing substrates, not the coefficient count: a single substrate
  // taken several times (8 citric acid -> 9 acetonedicarboxylic) is a redistribution of one molecule
  // and is still a real impossibility to refuse.
  if (substrates.length >= 2) return 'n/a';   // convergent: outside the single-substrate model

  const bottleneck = packingBottleneck(bins, items);
  const culprit = bottleneck ? products.find((entry) => carbonOf(entry) === bottleneck.size) : undefined;
  const detail = bottleneck && culprit
    ? `${bottleneck.needed} × ${speciesLabel(culprit)} need ${bottleneck.needed} substrate molecules, but only ${bottleneck.capacity} can each supply one`
    : `${products.map((entry) => `${entry.coefficient ?? 1} × ${speciesLabel(entry)}`).join(' + ')} from ${substrates.map((entry) => `${entry.coefficient ?? 1} × ${speciesLabel(entry)}`).join(' + ')}`;
  // The cheap version of the same test, and the most communicative: scale to one main substrate
  // and show the coefficients that are not whole numbers.
  const main = substrates.reduce((a, b) => (carbonOf(b) > carbonOf(a) ? b : a));
  const mainCoefficient = main.coefficient ?? 1;
  const fractions = [...step.reactants, ...step.products]
    .map((entry) => ({ label: speciesLabel(entry), coefficient: entry.coefficient ?? 1 }))
    .filter(({ coefficient }) => (coefficient / mainCoefficient) % 1 !== 0)
    .map(({ label, coefficient }) => `${formatFraction(coefficient, mainCoefficient)} ${label}`);
  const fractionNote = fractions.length ? ` At one ${speciesLabel(main)} the coefficients are ${fractions.join(', ')}.` : '';
  return { ok: false, reason: `the equation can only balance by taking more product molecules than the substrate molecules can form: ${detail}. A product's carbons come from a single substrate molecule.${fractionNote}` };
}

/** A species the author named in the step prose: the systematic name, the isomeric SMILES
 *  written beside it, and the SMILES its name resolved to (resolved by the worker, which has
 *  the network; the subworker only compares). An empty `nameSmiles` means the name could not
 *  be resolved and is reported as unchecked, never as a disagreement. */
export interface RouteLabelInput {
  role: 'reactant' | 'product' | 'agent';
  byproduct?: boolean;
  /** Optional, because a label can carry facts that need no name: which side a species is on and
   *  whether it is a co-product. A caller that writes names (the names-first contract) always
   *  supplies one and is unaffected. */
  name?: string;
  smiles: string;
  nameSmiles?: string[];
}

export interface RouteAuditInput {
  steps: string[];
  carriers?: Array<string | null | undefined>;
  /** A declared racemate, per step or for the whole route: open stereocentres on those steps
   *  are reported, not refused. */
  racemic?: boolean | Array<boolean | null | undefined>;
  /** A declared rearrangement, per step or for the whole route: a 1,2-shift or a new bond at an
   *  unactivated carbon on those steps is reported, not refused. */
  rearrangement?: boolean | Array<boolean | null | undefined>;
  /** A declared radical or C–H functionalisation, per step or for the whole route: a new bond at
   *  an unactivated carbon on those steps is reported, not refused. */
  radical?: boolean | Array<boolean | null | undefined>;
  /** The requested target as SMILES. When given, the route must form it. */
  target?: string | null;
  /** Per-step species labels. Each label's name is checked against the structure its SMILES
   *  denotes, so a name for a different compound is refused alongside an unbalanced step. */
  labels?: Array<Array<RouteLabelInput | null | undefined> | null | undefined>;
  /** For a product SMILES as written in a step: the stereo choices it really leaves open, when
   *  the full RDKit could enumerate them (0: only one stereoisomer can exist, as for tropinone's
   *  fixed, meso bridgeheads; 1: only a choice between mirror images). Caps the product's
   *  unspecified count; a product not listed keeps the labeller's count. */
  stereoChoices?: Record<string, StereoChoice | number | null | undefined>;
}

/** What the full RDKit says a species written without stereo really leaves open. */
export interface StereoChoice { open: number; mirrorOnly: boolean }

/** A stereoChoices entry as given: the current object, or a bare count from an older runtime
 *  (where 1 meant an enantiomer pair). */
/** Read a balanced step as a C–C graph edit (chemistrySkeleton.ts) and keep the facts on the
 *  step. Returns the refusal, or null when the skeleton change is explained or declared. A step
 *  the search cannot settle is never refused for it. */
async function checkSkeleton(step: RouteStepAudit, declared: { rearrangement: boolean; radical: boolean }): Promise<string | null> {
  const species = (side: RouteSpeciesSummary[]) => side.map(entry => ({ smiles: entry.canonicalSmiles, coefficient: entry.coefficient }));
  let report: SkeletonReport;
  try {
    report = await skeletonChange(species(step.reactants), species(step.products));
    const bonds = await bondLedger(species(step.reactants), species(step.products));
    if (Object.keys(bonds).length) step.bonds = bonds;
  } catch (error) {
    // Record that the check did not run, rather than returning as though it had passed. Without
    // this the step carries no skeleton report at all, so it is not even counted as unchecked and
    // the report reads exactly like a step whose bonds were examined and found sound.
    step.skeleton = {
      change: 'unchecked', formed: 0, cleaved: 0, ringSizes: [], migration: false,
      reorganised: false, unactivated: 0, unactivatedHetero: 0, heteroElements: [],
      reason: `the bond-edit check failed: ${error instanceof Error ? error.message : String(error)}`,
    };
    return null;
  }
  step.skeleton = report;
  if (declared.rearrangement) step.rearrangement = true;
  if (declared.radical) step.radical = true;
  if (report.change === 'unchecked') return null;
  const unactivatedNote = 'a carbon nothing activates — no leaving group, metal, heteroatom or multiple bond on it, and not next to a carbonyl, alkene or arene';
  // A rearrangement is the only thing that explains a 1,2-shift; an unactivated carbon reacting
  // is also explained by a radical or C–H functionalisation.
  if (report.migration && !declared.rearrangement) {
    return 'the carbon skeleton is rearranged: a carbon leaves one carbon and bonds to its neighbour (a 1,2-shift), so a C–C bond breaks and another forms. '
      + 'If this step is a rearrangement (Wagner–Meerwein, pinacol, benzilic acid, Favorskii, Wolff…), name it in this step\'s prose; if not, the product does not follow from the reactants';
  }
  if (report.reorganised && !declared.rearrangement) {
    return 'the carbon skeleton is reorganised: a C–C bond is broken while its two carbons stay joined in the product, and new C–C bonds form elsewhere, so the starting skeleton cannot simply close to the product. '
      + 'Check that the precursor\'s carbons are where the product needs them (a cyclisation forms bonds, it does not move branches); if this step is a rearrangement (Cope, ring expansion…), name it in this step\'s prose';
  }
  if (declared.rearrangement || declared.radical) return null;
  if (report.unactivated > 0) {
    const ring = report.ringSizes.length ? ` (closing a ${report.ringSizes.join('-, ')}-membered ring)` : '';
    return `a new C–C bond${ring} forms at ${unactivatedNote}, so the product does not follow from the reactants as written. `
      + 'Check which carbon reacts (the regiochemistry) and the amounts of each reactant; if a rearrangement or a radical or C–H functionalisation is intended, name it in this step\'s prose';
  }
  if (report.unactivatedHetero > 0) {
    const bonds = report.heteroElements.map(element => `C–${element}`).join(', ');
    return `a new ${bonds} bond forms at ${unactivatedNote}, so the product does not follow from the reactants as written. `
      + 'Check which carbon reacts (the regiochemistry: an enol or enolate reacts only at the α-carbon); if a radical or C–H functionalisation is intended (light, NBS, a peroxide initiator…), name it in this step\'s prose';
  }
  return null;
}

/** Whether a centre is the Cys alpha carbon on the left and the Ala alpha carbon on the right.
 *
 *  Desulfurisation replaces the Cβ–S branch with a Cβ–H3 branch. The alpha geometry is untouched,
 *  but CIP ranks the new methyl above the old CH2SH and the letter changes from R/S to its
 *  opposite. Treat this one curated transformation as stereo-preserving when every OTHER branch
 *  agrees; without it the audit calls a correct Cys→Ala step an inversion.
 */
/** Whether a centre is an alpha carbon whose free N-terminal amine became an amide.
 *
 *  Native chemical ligation acylates the acceptor Cys N-terminus. The alpha geometry is unchanged;
 *  CIP only sees a different N-substituent. Match the other branches and treat this as preserved.
 */
function nAcylatedCentre(left: StereoGraph, a: number, right: StereoGraph, b: number): boolean {
  const leftN = left.neighbours[a].find((entry) => left.atoms[entry.atom].z === 7
    && left.atoms[entry.atom].hydrogens >= 2);
  const rightN = right.neighbours[b].find((entry) => right.atoms[entry.atom].z === 7
    && right.atoms[entry.atom].hydrogens <= 1
    && right.neighbours[entry.atom].some((neighbour) => right.atoms[neighbour.atom].z === 6
      && right.neighbours[neighbour.atom].some((oxygen) => right.atoms[oxygen.atom].z === 8)));
  if (!leftN || !rightN) return false;
  const signature = (graph: StereoGraph, centre: number, skip: number): string =>
    graph.neighbours[centre]
      .filter((entry) => entry.atom !== skip)
      .map((entry) => `${graph.atoms[entry.atom].z}:${graph.atoms[entry.atom].hydrogens}`)
      .sort().join(',');
  return signature(left, a, leftN.atom) === signature(right, b, rightN.atom);
}

function cysToAlaCentre(left: StereoGraph, a: number, right: StereoGraph, b: number): boolean {
  const leftCarbon = left.neighbours[a].find((entry) => left.atoms[entry.atom].z === 6
    && left.neighbours[entry.atom].some((neighbour) => left.atoms[neighbour.atom].z === 16));
  const rightCarbon = right.neighbours[b].find((entry) => right.atoms[entry.atom].z === 6
    && right.atoms[entry.atom].hydrogens === 3
    && !right.neighbours[entry.atom].some((neighbour) => right.atoms[neighbour.atom].z === 16));
  if (!leftCarbon || !rightCarbon) return false;
  const signature = (graph: StereoGraph, centre: number, skip: number): string =>
    graph.neighbours[centre]
      .filter((entry) => entry.atom !== skip)
      .map((entry) => `${graph.atoms[entry.atom].z}:${graph.atoms[entry.atom].hydrogens}`)
      .sort().join(',');
  return signature(left, a, leftCarbon.atom) === signature(right, b, rightCarbon.atom);
}

function stereoChoiceOf(value: StereoChoice | number | null | undefined): StereoChoice | null {
  if (typeof value === 'number') return value >= 0 ? { open: value, mirrorOnly: value === 1 } : null;
  if (value && typeof value === 'object' && typeof value.open === 'number' && value.open >= 0) return { open: value.open, mirrorOnly: value.mirrorOnly === true };
  return null;
}

export async function auditRoute(input: RouteAuditInput, budget?: ChemistryCapBudget): Promise<RouteAudit> {
  const maxStepCount = routeStepCeiling(budget);
  const maxPerStep = Math.max(MAX_SPECIES_PER_STEP_FLOOR, maxSpeciesPerStep(budget));
  const maxTotal = Math.max(MAX_SPECIES_TOTAL_FLOOR, maxSpeciesTotal(budget));
  const steps = Array.isArray(input?.steps) ? input.steps : [];
  if (!steps.length || steps.length > maxStepCount) throw new Error(`A route needs between one and ${maxStepCount} steps.`);
  const carriers = Array.isArray(input?.carriers) ? input.carriers : [];
  const racemicInput = input?.racemic;
  const declaredRacemic = (index: number): boolean => Array.isArray(racemicInput)
    ? Boolean(racemicInput[index])
    : racemicInput === true;
  const rearrangementInput = input?.rearrangement;
  const declaredRearrangement = (index: number): boolean => Array.isArray(rearrangementInput)
    ? Boolean(rearrangementInput[index])
    : rearrangementInput === true;
  const radicalInput = input?.radical;
  const declaredRadical = (index: number): boolean => Array.isArray(radicalInput)
    ? Boolean(radicalInput[index])
    : radicalInput === true;
  const audited: RouteStepAudit[] = [];
  const cache: SummaryCache = new Map();
  let totalSpecies = 0;
  const labelInput: Array<Array<RouteLabelInput | null | undefined> | null | undefined> =
    Array.isArray(input?.labels) ? input.labels : [];

  for (const [index, raw] of steps.entries()) {
    const reaction = typeof raw === 'string' ? raw.trim() : '';
    const step: RouteStepAudit = {
      index, reaction, ok: false, reactants: [], agents: [], products: [],
      balanced: null, chargeBalanced: null, differences: [], unspecifiedStereocentres: 0,
    };
    try {
      // An empty step is one the application could not build: a species on it has no resolved
      // structure. It keeps its place so later steps keep their numbers.
      if (!reaction) throw new Error('This step could not be built: a species it names has no resolved structure.');
      if (reaction.length > MAX_REACTION_CHARS) throw new Error(`A step must be a reaction SMILES under ${MAX_REACTION_CHARS} characters.`);
      const { reactants: reactantField, agents: agentField, products: productField } = splitReactionSmiles(reaction);
      // Group each side's fragments back into the species the author declared, so a salt counts
      // once and takes one coefficient. Without labels this is exactly the old behaviour.
      const stepLabels = Array.isArray(labelInput[index]) ? labelInput[index]!.filter(Boolean) : [];
      const nameOf = namerFor(stepLabels);
      const reactants = await summarizeFieldGrouped(reactantField, declaredFor(stepLabels, 'reactant'), cache);
      const agents = await summarizeFieldGrouped(agentField, declaredFor(stepLabels, 'agent'), cache);
      const products = await summarizeFieldGrouped(productField, declaredFor(stepLabels, 'product'), cache);
      if (!reactants.length || !products.length) throw new Error('A step needs at least one reactant and one product.');
      const count = reactants.length + agents.length + products.length;
      if (count > maxPerStep) throw new Error(`A step may name at most ${maxPerStep} species.`);
      totalSpecies += count;
      if (totalSpecies > maxTotal) throw new Error(`A route may name at most ${maxTotal} species.`);
      let balance = stepBalance(reactants, agents, products);
      // Whether the refusals below overrode an equation whose ATOMS already balance. They are
      // chemistry objections, not arithmetic ones, and the repairs further down (refiling a
      // reactant as an agent, flipping a species to the other side) exist to close an equation
      // that does not add up. Running them on a step refused for chemistry hands the author a
      // second, contradictory instruction derived from a balance that was never the complaint.
      const balancedBeforeRefusals = balance.balanced;
      // A step whose products ARE its reactants balances trivially — both sides hold the same
      // species, so the arithmetic says yes while nothing happened. Found 2026-10-13: nothing
      // else catches it. The bond summary of a step that changes no bond is the empty string
      // (moleculeInspection `if (!parts.length) return ''`), so it is not merely unreported, it
      // is invisible. Left standing it moves the blame downstream: a deprotection the author
      // forgot to apply to the structure passes here, and the route fails at the NEXT step,
      // which is the one that gets named.
      if (transformsNothing(reactants, products)) {
        balance = { ...balance, balanced: false, differences: [
          'This step\'s products are the same species as its reactants, so it makes and breaks nothing: the equation balances only because both sides are identical. If something is added or removed here, give the product the structure it has AFTER that change. If this is an isolation or a purification rather than a reaction, take it out of the route.',
        ] };
      }
      // A free oxide or nitride is never the species the author meant, and it hands the solver a
      // degree of freedom that can make a wrong equation balance. Refuse the balance and name it,
      // rather than reporting a verdict the arithmetic supports and the chemistry does not.
      const freeAnions = [...reactants, ...products]
        .map(freeMultiplyChargedAnion).filter((value): value is string => value !== null);
      if (freeAnions.length) {
        const names = [...new Set(freeAnions)].map(value => `"${value}"`).join(', ');
        balance = { ...balance, balanced: false, differences: [
          `${names} ${freeAnions.length > 1 ? 'are' : 'is'} a free multiply-charged anion, which is not a species a route consumes or releases: name the salt, the hydroxide or the acid that carries it. As written it also leaves the balance underdetermined, so an equation that is wrong can still be solved.`,
        ] };
      }
      // A lone atom of an element that only exists as a diatomic molecule, anywhere in the step.
      // Agents are included on purpose: that is where it hides, because an Agent takes no part in
      // the balance and so nothing else in the check ever looks at it. Not reported on a step
      // declared radical, where an atom genuinely is a species.
      if (!declaredRadical(index)) {
        // The role matters, because WHY it goes unnoticed differs by side and the first version of
        // this message asserted the Agents case for both. Measured on a real route: the model wrote
        // bromine as a lone atom under REACTANTS, the coefficient solver scaled it to 2, and the
        // equation balanced — "benzene (C6H6) + 2 bromine (Br)". The message told the author it
        // "takes no part in the balance", which was false there, and three fix rounds failed to
        // correct it.
        const lone = ([['reactant', reactants], ['agent', agents], ['product', products]] as const)
          .flatMap(([role, list]) => list.flatMap((entry) => {
            const found = loneAtomOfDiatomicElement(entry);
            return found ? [{ role, ...found }] : [];
          }));
        if (lone.length) {
          const unique = [...new Map(lone.map((entry) => [`${entry.role}:${entry.written}`, entry])).values()];
          const named = unique.map((entry) => `\`${entry.written}\` should be \`${entry.correct}\``).join('; ');
          const balanced = unique.some((entry) => entry.role !== 'agent');
          step.monatomicSpecies = `${named}. A lone atom of that element is not a species a route uses: its free form is diatomic. ${balanced
            ? 'Because a lone atom carries one atom, the coefficient solver can scale it to whatever the equation needs, so the step balances around a species that does not exist — which is why nothing else in the check objects.'
            : 'Listed under Agents it takes no part in the balance, so nothing else in the check compares it with the name beside it.'}`;
        }
      }
      // An inverted stereocentre balances perfectly, so it has to be refused separately.
      const inverted = balance.balanced
        ? await invertedConfiguration(reactants, products, nameOf)
        : '';
      // Kept out of the balance channel: the atoms DO balance, and saying otherwise sends the
      // reader to count them. Carried as `stereoProblem` and blocked below, exactly as
      // `skeletonProblem` is. SPPS-FIXES-2026-10-17 fix 8.
      const mayRepairBalance = !balancedBeforeRefusals && freeAnions.length === 0 && !inverted;
      // A reactant-side species that takes no part in the only balance is a reagent or a
      // condition (a catalyst, a solvent) the author listed with the reactants: file it under
      // agents and check again, rather than refusing an otherwise balanced step. Products are
      // never moved — a product that takes no part is a real error.
      // Not attempted when the atoms already balanced and a refusal above overrode it: the solver
      // will always find SOME other solution, and the one it finds drops a declared species.
      // Measured 2026-10-12 on a decalin-2,7-dione monoketalisation refused for a (false)
      // inversion: the retry closed the equation as "6 ethane-1,2-diol -> monoketal + 9 water",
      // with the starting dione at coefficient 0, and told the author to move their own starting
      // material to Agents. One model followed that for all three fix rounds and never recovered.
      if (!balance.balanced && mayRepairBalance && reactants.length > 1) {
        const moved = agentsThatBalance(reactants, agents, products);
        if (moved) {
          const kept = reactants.filter((_, position) => !moved.includes(position));
          const asAgents = [...agents, ...moved.map(position => reactants[position])];
          const retried = stepBalance(kept, asAgents, products);
          if (retried.balanced) {
            // Say what was assumed. The arithmetic is the same whether the species is a condition
            // that was never consumed or a reagent that was consumed and whose product the author
            // forgot — so moving it in silence reported a balanced step for the exact mistake the
            // request warns about ("if a reagent is used up, list it as a reactant and name what it
            // becomes"). Measured: a coupling reagent listed under Reactants with its co-product
            // omitted came back balanced, no differences, and refiled under Agents under a bare
            // formula. The verdict is not flipped on a guess; the reading is named instead.
            const refiled = moved.map(position => nameOf(reactants[position]) ?? reactants[position].formula ?? reactants[position].canonicalSmiles);
            const list = refiled.map(name => `"${name}"`).join(' and ');
            // One explicit edit, named: either reading closes the equation, and only the author knows which.
            const many = refiled.length > 1;
            step.refiledReactant = `${list} ${many ? 'were' : 'was'} listed under Reactants, and the step balances only if ${many ? 'they take' : 'it takes'} no part, so the check treated ${many ? 'them' : 'it'} as ${many ? 'conditions' : 'a condition'}. Move ${list} to Agents, name under Products the ${many ? 'products they become' : 'product it becomes'}, or split this step if it is doing two transformations at once — ${many ? 'those species then belong' : 'that species then belongs'} to whichever part consumes ${many ? 'them' : 'it'}.`;
            reactants.splice(0, reactants.length, ...kept);
            agents.splice(0, agents.length, ...asAgents);
            balance = retried;
          }
        }
      }
      // Still refused: when moving one species to the other side makes the step balance (water
      // written as a reactant in an oxidation that forms it), say so — the totals alone did not
      // tell the author which species or which way.
      // Same guard as the refiling retry: a step whose atoms balanced has nothing to tell the
      // author about which species to move, and saying it anyway buries the real objection.
      if (!balance.balanced && !balance.unchecked && mayRepairBalance) {
        const flip = agentRoleThatBalances(reactants, agents, products, nameOf) || sideFlipThatBalances(reactants, agents, products, nameOf);
        if (flip) balance.differences = balance.differences.map(entry => `${entry} ${flip}`);
      }
      // The solved coefficients travel with the species so the report can show the equation
      // that actually balanced, not the 1:1:1:1 the author likely meant.
      [...reactants, ...agents, ...products].forEach((entry, position) => {
        const coefficient = balance.coefficients?.[position];
        if (typeof coefficient === 'number' && coefficient > 0) entry.coefficient = coefficient;
      });
      step.reactants = reactants;
      step.agents = agents;
      step.products = products;
      step.balanced = balance.balanced;
      if (balance.unchecked) step.balanceUnchecked = balance.differences.join(' ');
      step.chargeBalanced = balance.chargeBalanced;
      step.differences = balance.differences;
      if (inverted) step.stereoProblem = inverted;
      // Only the species the step makes are the route's responsibility to specify. A purchased
      // reagent with stereocentres (a commercial mixture) is not something the author chose, and
      // an intermediate is checked in the step that produces it, so products alone cover every
      // species the route creates. Agents/solvents and starting materials are left out.
      // RDKit's labeller counts every unassigned centre, including bridgeheads a small cage fixes
      // (tropinone's two, which make it meso) — a question the author cannot answer. Where the
      // enumeration says fewer real choices remain, use that.
      // A reactant that is itself stereo-open (α-pinene given without descriptors) is racemic, so a
      // product whose only open choice is its mirror image is racemic too: racemic in, racemic out.
      const racemicReactant = reactants.some((entry) => (stereoChoiceOf(input.stereoChoices?.[entry.input])?.open ?? 0) >= 1);
      for (const entry of products) {
        const choice = stereoChoiceOf(input.stereoChoices?.[entry.input]);
        if (!choice) continue;
        const effective = choice.mirrorOnly && racemicReactant ? 0 : choice.open;
        if (effective < entry.unspecifiedStereocentres) entry.unspecifiedStereocentres = effective;
      }
      step.unspecifiedStereocentres = products.reduce((sum, entry) => sum + entry.unspecifiedStereocentres, 0);
      if (step.unspecifiedStereocentres > 0 && declaredRacemic(index)) step.racemic = true;
      step.ok = true;
    } catch (error) {
      step.error = error instanceof Error ? error.message : 'The step could not be parsed.';
    }
    audited.push(step);
  }

  // The author's names, checked against the structures they were written beside. This is the
  // deterministic half of the prose/name/structure gate: a name is resolved to a graph
  // outside this subworker, and here two RDKit canonical forms are compared. A name that
  // resolves to a different compound is as much a refusal as an unbalanced equation.
  const labels = Array.isArray(input?.labels) ? input.labels : [];
  let namesUnresolved = 0;
  for (const step of audited) {
    if (!step.ok) continue;
    const supplied = Array.isArray(labels[step.index]) ? labels[step.index]! : [];
    for (const raw of supplied) {
      if (!raw || typeof raw.smiles !== 'string' || !raw.smiles.trim()) continue;
      if (raw.role !== 'reactant' && raw.role !== 'product' && raw.role !== 'agent') continue;
      // A label may arrive without a name. Putting a species on its side and marking it a
      // co-product needs no name; only COMPARING a name against a structure does. Gating the
      // whole label on a name meant a nameless co-product was never flagged, and `organicMains`
      // below reads an unflagged organic product as a main one — so the stereo excusal would
      // hold a route to centres in species it had already discarded.
      const named = typeof raw.name === 'string' && Boolean(raw.name.trim());
      let declared: RouteSpeciesSummary;
      try { declared = await summarize(raw.smiles, cache); } catch { continue; }
      const candidates = (Array.isArray(raw.nameSmiles) ? raw.nameSmiles : [])
        .filter((entry): entry is string => typeof entry === 'string' && entry.length > 0);
      // A structure carrying a dummy atom is an ABSTRACTION: the author has deliberately left
      // part of it unspecified, an attachment to something not drawn, which is what the engine
      // itself asks them to do. No catalogue record can match such a structure, so resolving the
      // name and comparing would report a disagreement that is really just the abstraction —
      // and the only way to satisfy it would be to write a VAGUER name, one the references
      // cannot resolve at all. Leave the name unchecked rather than wrong. A dummy atom survives
      // canonicalisation as `*` and no real species contains one, so the test is exact.
      const abstracted = declared.canonicalSmiles.includes('*');
      let nameOk: boolean | undefined;
      if (!named) {
        // Nothing to compare, and not counted as unresolved: no name was offered, so none failed.
      } else if (abstracted) {
        // Not checked, and deliberately not counted as unresolved: the name resolved fine, it is
        // the structure that is partly undrawn.
      } else if (candidates.length) {
        nameOk = false;
        for (const candidate of candidates) {
          try {
            const resolved = await summarize(candidate, cache);
            if (resolved.canonicalSmiles === declared.canonicalSmiles) { nameOk = true; break; }
            if (resolved.skeletonSmiles === declared.skeletonSmiles && resolved.charge === declared.charge) {
              // Same constitution: a name that is silent about stereochemistry is not a
              // disagreement, but two explicit, different stereodescriptors are.
              if (!(resolved.stereocentres > 0 && declared.stereocentres > 0)) { nameOk = true; break; }
            }
          } catch {
            // An unparseable candidate is silence, not a disagreement.
          }
        }
      } else {
        namesUnresolved += 1;
      }
      const side = raw.role === 'reactant' ? step.reactants : raw.role === 'agent' ? step.agents : step.products;
      const target = side.find(entry => entry.canonicalSmiles === declared.canonicalSmiles)
        ?? side.find(entry => entry.input === raw.smiles.trim());
      if (target) {
        if (named) target.name = raw.name!.trim().slice(0, MAX_CHEMICAL_NAME);
        if (raw.byproduct === true) target.byproduct = true;
        if (typeof nameOk === 'boolean') target.nameOk = nameOk;
      }
      if (nameOk === false) {
        const problem = `the name "${raw.name!.trim().slice(0, 200)}" denotes a different structure than \`${declared.canonicalSmiles}\`${declared.formula ? ` (${declared.formula})` : ''}`;
        (step.nameProblems ??= []).push(problem);
      }
    }
  }

  // Provenance over the whole route rather than from step to step: a route may branch and
  // converge, so an intermediate can be consumed several steps after it is made. What must
  // hold is that it was made before it is consumed, and that no step floats free of the rest.
  const producers = new Map<string, number[]>();
  for (const step of audited) {
    if (!step.ok) continue;
    // A step that makes only inorganic species is preparing a reagent (NaNH2 from Na and
    // NH3, say), so what it makes does carry the route to the step that uses it.
    const preparesReagent = !step.products.some(canCarry);
    for (const product of step.products) {
      if (!preparesReagent && !canCarry(product)) continue;
      const list = producers.get(product.canonicalSmiles) ?? [];
      if (!list.includes(step.index)) list.push(step.index);
      producers.set(product.canonicalSmiles, list);
    }
  }

  const linkByKey = new Map<string, RouteLinkAudit>();
  const link = (from: number, to: number, reason: RouteLinkAudit['reason']): RouteLinkAudit => {
    const key = `${from}:${to}:${reason}`;
    let entry = linkByKey.get(key);
    if (!entry) { entry = { from, to, ok: reason === 'carried', reason, carried: [], skeletonOnly: [] }; linkByKey.set(key, entry); }
    return entry;
  };
  const addEdge = (map: Map<number, Set<number>>, key: number, value: number) => {
    const set = map.get(key) ?? new Set<number>();
    set.add(value);
    map.set(key, set);
  };
  const incoming = new Map<number, Set<number>>();
  const outgoing = new Map<number, Set<number>>();

  for (const step of audited) {
    if (!step.ok) continue;
    for (const reactant of step.reactants) {
      const producerSteps = producers.get(reactant.canonicalSmiles) ?? [];
      const earlier = producerSteps.filter(index => index < step.index);
      if (earlier.length) {
        const from = Math.max(...earlier);
        const entry = link(from, step.index, 'carried');
        if (!entry.carried.some(item => item.canonicalSmiles === reactant.canonicalSmiles)) {
          entry.carried.push({ canonicalSmiles: reactant.canonicalSmiles, formula: reactant.formula, heavyAtoms: reactant.heavyAtoms });
        }
        addEdge(incoming, step.index, from);
        addEdge(outgoing, from, step.index);
      } else {
        // Not produced by an earlier step: a starting material or reagent (possibly one the
        // route also regenerates later). A skeleton match against an earlier product still
        // means the wrong stereoisomer was carried forward.
        if (!canCarry(reactant)) continue;
        for (const producer of audited) {
          if (!producer.ok || producer.index >= step.index) continue;
          const match = producer.products.find(product => product.skeletonSmiles === reactant.skeletonSmiles && product.canonicalSmiles !== reactant.canonicalSmiles);
          if (!match) continue;
          const entry = link(producer.index, step.index, 'constitution-only');
          entry.skeletonOnly.push({ product: match.canonicalSmiles, reactant: reactant.canonicalSmiles, skeletonSmiles: reactant.skeletonSmiles });
          addEdge(incoming, step.index, producer.index);
          addEdge(outgoing, producer.index, step.index);
          break;
        }
      }
    }
  }

  // A declared carrier is checked by identity: it must be a reactant of this step and have
  // been produced by an earlier one.
  for (const step of audited) {
    if (!step.ok) continue;
    const declared = typeof carriers[step.index] === 'string' && carriers[step.index] ? carriers[step.index]!.trim() : '';
    if (!declared) continue;
    let canonical: string | null = null;
    try { canonical = (await summarize(declared, cache)).canonicalSmiles; } catch { canonical = null; }
    const inReactant = canonical ? step.reactants.some(entry => entry.canonicalSmiles === canonical) : false;
    const earlier = canonical ? (producers.get(canonical) ?? []).filter(index => index < step.index) : [];
    const entry = [...linkByKey.values()].find(item => item.to === step.index && item.from < step.index)
      ?? link(step.index, step.index, 'carried');
    entry.declaredCarrier = { input: declared, canonicalSmiles: canonical, inProduct: earlier.length > 0, inReactant };
    if (!(inReactant && earlier.length)) { entry.ok = false; entry.reason = 'declared-mismatch'; }
  }

  // Every step must connect: it consumes an intermediate from an earlier step, or it feeds
  // one to a later step, or it is the last step (the one that forms the target).
  const last = audited.length - 1;
  const isolated: number[] = [];
  for (const step of audited) {
    if (!step.ok || step.index === last) continue;
    if ((incoming.get(step.index)?.size ?? 0) > 0 || (outgoing.get(step.index)?.size ?? 0) > 0) continue;
    isolated.push(step.index);
  }

  // The target, when the request named one, must be a product of some step. Matching the
  // constitution only is a stereochemistry failure unless the target leaves its stereo open.
  let target: RouteTargetAudit | undefined;
  let requestedWithoutStereo = false;
  /** How many centres the request itself left open, so a step is held only to what was asked. */
  let openInTarget = 0;
  const requested = typeof input?.target === 'string' ? input.target.trim() : '';
  if (requested) {
    target = { input: requested, canonicalSmiles: null, formula: null, formedAt: null, reason: 'unparsed' };
    try {
      const wanted = await summarize(requested, cache);
      const formedBy = (match: (product: RouteSpeciesSummary) => boolean): number[] =>
        audited.filter(step => step.ok && step.products.some(match)).map(step => step.index);
      const exact = formedBy(product => product.canonicalSmiles === wanted.canonicalSmiles);
      const skeleton = formedBy(product => product.skeletonSmiles === wanted.skeletonSmiles);
      // Whether the request left ANY centre open, which is not the same as leaving them all open.
      // This used to be `stereocentres === 0` — no stereochemistry anywhere — so a target that
      // specified one centre and left another open counted as fully specified, and every step was
      // held to stereochemistry the request had not asked for.
      openInTarget = wanted.unspecifiedStereocentres;
      requestedWithoutStereo = openInTarget > 0;
      // Three ways to have formed it, in falling order of confidence: the same molecule; the same
      // molecule up to the centres the request left open; or, when the request specified nothing,
      // the same constitution. The middle one is new and is the case the author's own targets land
      // in — without it they could not be reported as formed by any route at all.
      const admitted = openInTarget > 0 && wanted.stereocentres > 0
        ? (await Promise.all(audited.map(async (step) => {
          if (!step.ok) return null;
          for (const product of step.products) {
            if (await productMatchesTarget(requested, product.input)) return step.index;
          }
          return null;
        }))).filter((index): index is number => index !== null)
        : [];
      // Tautomer-insensitive fallback. A guanidine (arginine) or imidazole (histidine) revealed at
      // the final deprotection can canonicalise to a different mobile-H tautomer than the requested
      // target names — the same molecule, but a different SMILES and a different stereo-stripped
      // skeleton — so `exact` and `skeleton` both miss it and the route reads as not-formed though
      // it made the compound. InChI normalises mobile H, so it compares equal; this can only ADD a
      // match. Computed only when the exact and open-centre tests have already failed, so a route
      // they settle pays nothing, and it falls back silently on a toolkit with no InChI support.
      const tautomerFull: number[] = [];
      const tautomerConstitution: number[] = [];
      if (!exact.length && !admitted.length) {
        const matchesTarget = await inchiTargetMatcher(requested);
        for (const step of audited) {
          if (!step.ok) continue;
          let full = false;
          let constitution = false;
          for (const product of step.products) {
            const same = await matchesTarget(product.input);
            full = full || same.full;
            constitution = constitution || same.constitution;
          }
          if (full) tautomerFull.push(step.index);
          else if (constitution) tautomerConstitution.push(step.index);
        }
      }
      const formed = exact.length ? exact
        : admitted.length ? admitted
        : tautomerFull.length ? tautomerFull
        : wanted.stereocentres === 0 ? skeleton : [];
      const formedAt = formed.length ? Math.max(...formed) : null;
      // What the route actually chose where the request left the choice open. Measured from the
      // product, not read out of the answer's prose: the request accepts either configuration, so
      // choosing one is not an error, but which one it chose is the author's to accept and before
      // this nothing reported it.
      const openCentres = formedAt !== null && openInTarget > 0
        ? await (async () => {
          for (const product of audited[formedAt].products) {
            const delivered = await deliveredAtOpenCentres(requested, product.input);
            if (delivered.length) return delivered;
          }
          return [];
        })()
        : [];
      // What the route DID form, when it formed the right constitution with the wrong
      // stereochemistry. Saying only "not its stereochemistry" leaves the author to diff two
      // structures by eye, and the one they cannot see is the one they wrote: measured
      // 2026-10-14, a model named its building block (2S) in prose and wrote the opposite
      // configuration in the structure beside it, then repeated the same answer when told.
      const deliveredStructure = !formed.length && skeleton.length
        ? (() => {
          const step = audited[Math.max(...skeleton)];
          const match = step?.products?.find(product => product.skeletonSmiles === wanted.skeletonSmiles);
          return match?.canonicalSmiles ?? null;
        })()
        : null;
      target = {
        input: requested, canonicalSmiles: wanted.canonicalSmiles, formula: wanted.formula,
        formedAt,
        reason: formed.length ? 'formed' : (skeleton.length || tautomerConstitution.length) ? 'stereo-mismatch' : 'not-formed',
        ...(deliveredStructure ? { deliveredStructure } : {}),
        ...(openCentres.length ? { openCentres } : {}),
      };
    } catch {
      // Left as `unparsed`: a target that cannot be read says nothing about the route.
    }
  }

  const links = [...linkByKey.values()].sort((a, b) => a.to - b.to || a.from - b.from);

  // Stereochemistry only has to be stated where it can reach the target. When the target was
  // requested without stereo, an intermediate whose configuration is lost before the target —
  // the step consuming it makes a product with nothing open (tropinone-2,4-dicarboxylic acid →
  // tropinone, meso), or makes the target whose only open choice is its mirror image (the
  // aldol adduct → the Wieland–Miescher ketone), or makes an intermediate that is itself lost
  // (isobornyl acetate → isoborneol → camphor) — need not be specified or declared racemic.
  // A target requested with stereo keeps every step held to it.
  // Runs whenever the target was formed, which is the change. It used to require the target to
  // have been requested WITHOUT stereochemistry, on the reasoning that a specified target should
  // hold every step to it. That conflates two different things: a centre that REACHES the target,
  // which must match it, and a centre DESTROYED before the target, which cannot affect it however
  // the target was written. Measured on real routes, every open centre in 219 species was a
  // sulfoxide sulfur — made by an oxidation, removed by the reduction after it, reaching nothing —
  // and because those routes have fully specified targets the excusal never ran and each one
  // blocked its step. The enumeration is no longer required either: the zero case is counted
  // below without it.
  if (target?.reason === 'formed' && target.formedAt !== null) {
    const organicMains = (step: RouteStepAudit) => step.products.filter(product => !product.byproduct && /C/.test(product.formula ?? ''));
    const lost = new Map<number, boolean>();
    for (let index = audited.length - 1; index >= 0; index -= 1) {
      const step = audited[index];
      if (!step.ok) continue;
      const mains = organicMains(step);
      const settled = mains.length > 0 && mains.every((product) => {
        // Nothing unspecified is settled by construction, and the toolkit has already counted
        // that for every species at any size. Asking the enumeration instead answered "unknown"
        // past 60 heavy atoms, so on a route whose intermediates run to 106 atoms nothing was
        // ever settled and no centre downstream of them could be excused.
        if (product.unspecifiedStereocentres === 0) return true;
        const choice = stereoChoiceOf(input.stereoChoices?.[product.input]);
        if (!choice) return false;
        // The mirror clause is only sound where the request left the choice open: delivering the
        // enantiomer of a target that specified its centres is wrong, not moot.
        return choice.open === 0 || (index === target!.formedAt && choice.mirrorOnly && requestedWithoutStereo);
      });
      const consumers = links.filter(item => item.from === index && item.to > index && item.ok).map(item => item.to);
      lost.set(index, settled || (consumers.length > 0 && consumers.every(to => lost.get(to) === true)));
    }
    for (const step of audited) {
      if (!step.ok || step.index === target.formedAt || step.unspecifiedStereocentres === 0 || step.racemic) continue;
      const consumers = links.filter(item => item.from === step.index && item.to > step.index && item.ok).map(item => item.to);
      if (consumers.length && consumers.every(to => lost.get(to) === true)) step.stereoNotRequired = true;
    }
  }

  // A reason that is already a sentence keeps its own full stop. Every check below ends its
  // message with one, and appending another put ".." in front of the model on most routes.
  const sentence = (text: string) => (/[.!?]$/.test(text.trim()) ? text.trim() : `${text.trim()}.`);
  const blocked: string[] = [];
  for (const step of audited) {
    if (!step.ok) { blocked.push(`Step ${step.index + 1}: ${step.error ?? 'could not be parsed.'}`); continue; }
    for (const problem of step.nameProblems ?? []) blocked.push(`Step ${step.index + 1}: ${sentence(problem)}`);
    if (!step.balanced) {
      blocked.push(step.balanceUnchecked
        ? `Step ${step.index + 1} was not checked for balance: ${sentence(step.balanceUnchecked)}`
        : `Step ${step.index + 1} is not balanced: ${sentence(step.differences.join('; '))}`);
      continue;
    }
    if (step.stereoProblem) {
      blocked.push(`Step ${step.index + 1}: ${sentence(step.stereoProblem)}`);
      continue;
    }
    const packing = checkPerMoleculePacking(step);
    if (packing !== 'n/a' && 'unchecked' in packing) {
      step.assemblyUnchecked = packing.unchecked;
    } else if (packing !== 'n/a' && !packing.ok) {
      step.assemblyProblem = packing.reason;
      blocked.push(`Step ${step.index + 1}: ${sentence(packing.reason)}`);
      continue;
    }
    const skeletonProblem = await checkSkeleton(step, { rearrangement: declaredRearrangement(step.index), radical: declaredRadical(step.index) });
    if (skeletonProblem) {
      step.skeletonProblem = skeletonProblem;
      blocked.push(`Step ${step.index + 1}: ${sentence(skeletonProblem)}`);
      continue;
    }
    if (step.unspecifiedStereocentres > 0 && !step.racemic && !step.stereoNotRequired) blocked.push(`Step ${step.index + 1} leaves ${step.unspecifiedStereocentres} stereocentre(s) or double bond(s) unspecified.`);
  }
  for (const link of links) {
    if (link.ok) continue;
    if (link.reason === 'declared-mismatch') blocked.push(`The intermediate declared as entering step ${link.to + 1} is not the same structure on both sides.`);
    else if (link.reason === 'constitution-only') blocked.push(`Step ${link.from + 1} → ${link.to + 1}: the intermediate has the same constitution but different stereochemistry or charge.`);
    else if (link.reason === 'no-overlap') blocked.push(`Step ${link.from + 1} → ${link.to + 1}: no intermediate is carried over.`);
    else blocked.push(`Step ${link.from + 1} → ${link.to + 1}: could not be checked because a step failed to parse.`);
  }
  for (const index of isolated) blocked.push(`Step ${index + 1} is disconnected: it neither uses an intermediate from an earlier step nor produces one used later.`);
  // A step that failed to parse cannot be searched for the target, so only a fully parsed
  // route is refused for not forming it.
  if (target && audited.every(step => step.ok)) {
    if (target.reason === 'not-formed') blocked.push(`No step forms the target ${target.canonicalSmiles} (${target.formula}).`);
    else if (target.reason === 'stereo-mismatch') blocked.push(`A step forms the target's constitution but not its stereochemistry (${target.canonicalSmiles}).`);
  }

  return { steps: audited, links, continuous: blocked.length === 0, blocked, isolated, ...(target ? { target } : {}), ...(namesUnresolved ? { namesUnresolved } : {}) };
}
