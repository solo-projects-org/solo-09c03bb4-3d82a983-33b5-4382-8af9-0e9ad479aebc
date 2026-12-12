"""Alias assignment for person references.

Every ``ref`` is assigned a fixed pseudonym in the order it first appears in
the transcript body: 人物1, 人物2, ...  References that are directly or
indirectly connected by *active* <link> relations share the pseudonym of the
earliest-appearing reference in their component.

Because ranks only ever grow, a reference that appears later can never become
"earliest": discovering a new ref therefore never renames anybody.  Aliases
change only when the relation graph changes (a <link> closes, or an editor
disables/enables one).  That keeps ingest linear in the number of paragraphs
while still sharing aliases transitively.

The graph structure itself is bounded by the number of people and relations,
not by the number of paragraphs.
"""

INF = float("inf")


def alias_for_rank(rank: int) -> str:
    return "人物" + str(rank)


class AliasGraph:
    def __init__(self):
        self.ranks = {}          # ref -> first-appearance rank (1-based)
        self.next_rank = 1
        self.edges = {}          # relation id -> list of refs (document order)
        self.order = []          # relation ids in document order
        self.disabled = set()
        self.aliases = {}        # ref -> pseudonym (only refs seen in the body)
        self._parent = {}        # union-find over refs (incl. link-only refs)
        self._minimum = {}       # component root -> smallest rank in it
        self._dirty = False

    # -------------------------------------------------------------- discovery

    def note_ref(self, ref: str) -> str:
        """Record the first appearance of *ref* in the body and return its alias."""
        if ref not in self.ranks:
            self.ranks[ref] = rank = self.next_rank
            self.next_rank += 1
            self._ensure_uf()
            self._add_node(ref)
            root = self._find(ref)
            if self._minimum.get(root, INF) > rank:
                self._minimum[root] = rank
            self.aliases[ref] = alias_for_rank(self._minimum[root])
        return self.aliases[ref]

    def add_edge(self, relation_id: str, refs):
        self.edges[relation_id] = list(refs)
        self.order.append(relation_id)
        self._ensure_uf()
        for ref in refs:
            self._add_node(ref)
        for ref in refs[1:]:
            self._union(refs[0], ref)

    def has_edge(self, relation_id: str) -> bool:
        return relation_id in self.edges

    def set_active(self, relation_id: str, active: bool):
        changed = (relation_id in self.disabled) == bool(active)
        if active:
            self.disabled.discard(relation_id)
        else:
            self.disabled.add(relation_id)
        if changed:
            # A disabled edge cannot be un-unioned, so rebuild from scratch.
            self._dirty = True

    def is_active(self, relation_id: str) -> bool:
        return relation_id not in self.disabled

    # ------------------------------------------------------------ union-find

    def _add_node(self, ref):
        if ref not in self._parent:
            self._parent[ref] = ref
            self._minimum.setdefault(ref, INF)

    def _find(self, ref):
        parent = self._parent
        root = ref
        while parent[root] != root:
            root = parent[root]
        while parent[ref] != ref:
            parent[ref], ref = root, parent[ref]
        return root

    def _union(self, a, b):
        ra, rb = self._find(a), self._find(b)
        if ra == rb:
            return
        self._parent[rb] = ra
        self._minimum[ra] = min(self._minimum.get(ra, INF), self._minimum.get(rb, INF))
        self._minimum.pop(rb, None)

    def _ensure_uf(self):
        if not self._dirty:
            return
        self._parent = {}
        self._minimum = {}
        self._dirty = False
        for ref in self.ranks:
            self._add_node(ref)
        for ref, rank in self.ranks.items():
            self._minimum[ref] = rank
        for rid in self.order:
            if rid in self.disabled:
                continue
            refs = self.edges[rid]
            for ref in refs:
                self._add_node(ref)
            for ref in refs[1:]:
                self._union(refs[0], ref)

    # ------------------------------------------------------------ computation

    def component(self, ref):
        """Union-find root of *ref* under the currently active relations.

        Two refs share a pseudonym exactly when their components match, so
        this is the model-side clustering used by coreference evaluation.
        """
        self._ensure_uf()
        return self._find(ref)

    def recompute(self):
        """Rebuild aliases after a relation change.

        Returns the refs whose alias changed; only those paragraphs need a new
        version.
        """
        self._ensure_uf()
        changed = []
        for ref, rank in self.ranks.items():
            root = self._find(ref)
            name = alias_for_rank(self._minimum[root])
            if self.aliases.get(ref) != name:
                changed.append(ref)
            self.aliases[ref] = name
        return changed

    def link_info(self, relation_id):
        if relation_id not in self.edges:
            return None
        return {
            "id": relation_id,
            "target": list(self.edges[relation_id]),
            "active": self.is_active(relation_id),
        }

    def links(self):
        return [self.link_info(rid) for rid in self.order]
