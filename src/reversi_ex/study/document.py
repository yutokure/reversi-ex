"""Own a study tree independently of the live match and analysis jobs."""

from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from reversi_ex.ai.profiles import DifficultyId, EngineId, EngineProfile, resolve_profile
from reversi_ex.application.configuration import AnalysisConfig
from reversi_ex.application.match import MatchEnded, MatchSession, MoveApplied, TurnPassed
from reversi_ex.domain import (
    MODE_DEFINITIONS, Cell, Color, Coordinate, MatchResult, Mode, Position, Victory, apply_move, resolve_turn,
)

from .metadata import StudyMetadata

if TYPE_CHECKING:
    from reversi_ex.application.game import GameSession


def _default_profile(position: Position, *, terminal: bool) -> EngineProfile:
    topology = position.topology
    disc_count = len(position.stones) - position.stones.count(Cell.EMPTY)
    standard = (
        topology.width == topology.height == 8
        and not any(topology.wall_mask)
        and position.victory is Victory.MOST
        and (terminal or disc_count >= 4)
    )
    engine = EngineId.EGAROUCID if standard else EngineId.EX
    return resolve_profile(engine, DifficultyId.MASTER)


@dataclass(frozen=True, slots=True)
class StudyNode:
    node_id: int
    parent_id: int | None
    position: Position
    move: Coordinate | None = None
    passed: Color | None = None
    result: MatchResult | None = None
    annotation: str = ""


@dataclass(frozen=True, slots=True)
class StudyOrigin:
    document_id: str
    node_id: int
    position: Position
    preview_move: Coordinate | None = None
    mode: Mode | None = None

    @property
    def can_start_match(self) -> bool:
        return resolve_turn(self.position).result is None


class StudyDocument:
    """An owned snapshot of the main line, with independent branches and cursor."""

    def __init__(
        self,
        initial_position: Position,
        *,
        name: str = "研究",
        analysis_profile: EngineProfile | None = None,
        analysis_config: AnalysisConfig | None = None,
        document_id: str | None = None,
        analysis_revision: int = 0,
        mode: Mode | None = None,
        metadata: StudyMetadata | None = None,
    ) -> None:
        if document_id is not None and (not isinstance(document_id, str) or not document_id.strip()):
            raise ValueError("A study document ID must be non-empty text.")
        if type(analysis_revision) is not int or analysis_revision < 0:
            raise ValueError("Analysis revision must be a non-negative integer.")
        opening = resolve_turn(initial_position)
        if analysis_config is None:
            if analysis_profile is None:
                analysis_profile = _default_profile(initial_position, terminal=opening.result is not None)
            analysis_config = AnalysisConfig(analysis_profile, visible=True)
        elif analysis_profile is not None:
            raise ValueError("Specify one analysis configuration.")
        self._validate_analysis_config(analysis_config)

        self.name = name
        self.set_metadata(StudyMetadata(played_on=date.today()) if metadata is None else metadata)
        self._document_id = uuid4().hex if document_id is None else document_id
        self._source_match_id: str | None = None
        self._mode = None if mode is None else Mode(mode)
        if self._mode is not None:
            definition = MODE_DEFINITIONS[self._mode]
            definition.validate_dimensions(initial_position.topology.width, initial_position.topology.height)
            definition.select_victory(initial_position.victory)
        self._analysis_config = analysis_config
        self._analysis_revision = analysis_revision
        self._nodes = [StudyNode(0, None, initial_position, result=opening.result)]
        self._retired_nodes: set[int] = set()
        self._mainline_count = 1
        self._selected_node_id = 0
        self._history_line: range | tuple[int, ...] = range(1)
        self._selection_revision = 0
        self._preview: StudyNode | None = None
        self._preview_line: tuple[StudyNode, ...] = ()

    @classmethod
    def from_match(
        cls,
        session: "MatchSession | GameSession",
        *,
        name: str = "研究",
        analysis_profile: EngineProfile | None = None,
        analysis_config: AnalysisConfig | None = None,
        document_id: str | None = None,
        analysis_revision: int = 0,
        mode: Mode | None = None,
        metadata: StudyMetadata | None = None,
    ) -> "StudyDocument":
        """Copy the public rule history, selecting the source's displayed board."""
        document = cls(
            session.initial_position, name=name, analysis_profile=analysis_profile,
            analysis_config=analysis_config, document_id=document_id,
            analysis_revision=analysis_revision, mode=getattr(session, "mode", mode), metadata=metadata,
        )
        document._source_match_id = session.match_id
        displayed_sequence = session.displayed.sequence
        for entry in session.history[1:]:
            node_id = len(document._nodes)
            event = entry.event
            if isinstance(event, MoveApplied):
                node = StudyNode(node_id, node_id - 1, entry.position, move=event.move.coordinate)
            elif isinstance(event, TurnPassed):
                node = StudyNode(node_id, node_id - 1, entry.position, passed=event.color)
            elif isinstance(event, MatchEnded):
                node = StudyNode(node_id, node_id - 1, entry.position, result=event.result)
            else:
                continue
            document._nodes.append(node)
            if entry.sequence <= displayed_sequence:
                document._selected_node_id = node_id
        document._mainline_count = len(document._nodes)
        document._history_line = range(document._mainline_count)
        return document

    @classmethod
    def from_moves(
        cls, initial_position: Position, moves: tuple[Coordinate, ...], **settings,
    ) -> "StudyDocument":
        """Replay an independent single-line record without a source match."""
        if not moves:
            return cls(initial_position, **settings)
        session = MatchSession(uuid4().hex, initial_position)
        for coordinate in moves:
            session.submit_move(coordinate)
        document = cls.from_match(session, **settings)
        document._source_match_id = None
        return document

    @property
    def document_id(self) -> str:
        return self._document_id

    @property
    def source_match_id(self) -> str | None:
        return self._source_match_id

    @property
    def mode(self) -> Mode | None:
        return self._mode

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, name: str) -> None:
        if not isinstance(name, str):
            raise ValueError("Study name must be text.")
        self._name = name

    @property
    def metadata(self) -> StudyMetadata:
        return self._metadata

    def set_metadata(self, metadata: StudyMetadata) -> None:
        if not isinstance(metadata, StudyMetadata):
            raise ValueError("Study metadata is invalid.")
        self._metadata = metadata

    @property
    def initial_position(self) -> Position:
        return self._nodes[0].position

    @property
    def mainline(self) -> tuple[StudyNode, ...]:
        return tuple(self._nodes[:self._mainline_count])

    @property
    def nodes(self) -> tuple[StudyNode, ...]:
        """Return the append-only record, including retired nodes with saved references."""
        return tuple(self._nodes)

    @property
    def visible_branches(self) -> tuple[StudyNode, ...]:
        return tuple(node for node in self._nodes[self._mainline_count:] if node.node_id not in self._retired_nodes)

    @property
    def retired_branch_roots(self) -> tuple[int, ...]:
        return tuple(node.node_id for node in self._nodes[self._mainline_count:]
                     if node.node_id in self._retired_nodes and node.parent_id not in self._retired_nodes)

    @property
    def history_line_ids(self) -> range | tuple[int, ...]:
        return self._history_line

    @property
    def history_line(self) -> tuple[StudyNode, ...]:
        return tuple(self.node_by_id(node_id) for node_id in self._history_line)

    @property
    def selected_node(self) -> StudyNode:
        return self._nodes[self._selected_node_id]

    @property
    def displayed_node(self) -> StudyNode:
        return self._preview if self._preview is not None else self.selected_node

    @property
    def displayed_position(self) -> Position:
        return self.displayed_node.position

    @property
    def displayed_last_move(self) -> Coordinate | None:
        node = self.displayed_node
        while node.move is None and node.parent_id is not None:
            node = self.node_by_id(node.parent_id)
        return node.move

    @property
    def preview_position(self) -> Position | None:
        return self._preview.position if self._preview is not None else None

    @property
    def preview_node(self) -> StudyNode | None:
        return self._preview

    @property
    def selection_revision(self) -> int:
        return self._selection_revision

    def origin(self, *, for_match: bool = False) -> StudyOrigin:
        """Capture the visible board, including an active candidate preview."""
        origin = StudyOrigin(
            self.document_id, self._selected_node_id, self.displayed_position,
            self._preview_line[0].move if self._preview is not None else None,
            self.mode,
        )
        if for_match and not origin.can_start_match:
            raise ValueError("Cannot start a match when neither color can move.")
        return origin

    @property
    def analysis_profile(self) -> EngineProfile:
        return self.analysis_config.profile

    @property
    def analysis_config(self) -> AnalysisConfig:
        return self._analysis_config

    @property
    def analysis_revision(self) -> int:
        return self._analysis_revision

    def set_analysis_profile(self, profile: EngineProfile) -> None:
        self.set_analysis_config(replace(self.analysis_config, profile=profile))

    def set_analysis_config(self, config: AnalysisConfig) -> None:
        self._validate_analysis_config(config)
        if config != self._analysis_config:
            self._analysis_config = config
            self._analysis_revision += 1
            self.clear_preview()

    @staticmethod
    def _validate_analysis_config(config: AnalysisConfig) -> None:
        if not isinstance(config, AnalysisConfig) or not isinstance(config.profile, EngineProfile):
            raise ValueError("An analysis configuration with an EngineProfile is required.")
        if type(config.visible) is not bool:
            raise ValueError("Analysis visibility must be a boolean.")
        if config.scoring_id is not None and (
            not isinstance(config.scoring_id, str) or not config.scoring_id.strip()
        ):
            raise ValueError("Analysis scoring ID must be non-empty text or null.")

    def select_node(self, node_id: int) -> StudyNode:
        node = self.node_by_id(node_id)
        if node_id in self._retired_nodes:
            raise ValueError(f"Study branch {node_id} was deleted.")
        if node_id < self._mainline_count:
            self._history_line = range(self._mainline_count)
        else:
            path = [node_id]
            parent_id = node.parent_id
            while parent_id is not None:
                path.append(parent_id)
                parent_id = self.node_by_id(parent_id).parent_id
            path.reverse()
            children: dict[int | None, list[int]] = {}
            for child in self._nodes[node_id + 1:]:
                if child.node_id not in self._retired_nodes:
                    children.setdefault(child.parent_id, []).append(child.node_id)
            while len(next_ids := children.get(path[-1], ())) == 1:
                path.append(next_ids[0])
            self._history_line = tuple(path)
        return self._select(node)

    @property
    def history_bounds(self) -> tuple[int, int]:
        """Indices of the cursor and end of the currently chosen history line."""
        return self._history_line.index(self._selected_node_id), len(self._history_line) - 1

    def select_history_node(self, node_id: int) -> StudyNode:
        """Select by ID without changing the chosen path at a shared ancestor."""
        node = self.node_by_id(node_id)
        if node.node_id not in self._history_line:
            raise ValueError(f"Study node {node_id} is outside the current history line.")
        return self._select(node)

    def navigate_history(self, direction: Literal["first", "previous", "next", "latest"]) -> StudyNode:
        """Browse the chosen line, keeping its fork choices when stepping back."""
        current, last = self.history_bounds
        target = {"first": 0, "previous": max(0, current - 1),
                  "next": min(current + 1, last), "latest": last}[direction]
        if target == current:
            return self.selected_node
        return self._select(self.node_by_id(self._history_line[target]))

    def _select(self, node: StudyNode) -> StudyNode:
        if node.node_id != self._selected_node_id:
            self._selection_revision += 1
        self._selected_node_id = node.node_id
        self.clear_preview()
        return node

    def set_annotation(self, text: str, *, node_id: int | None = None) -> None:
        if node_id is None:
            node_id = self._selected_node_id
        node = self.node_by_id(node_id)
        if node_id in self._retired_nodes:
            raise ValueError(f"Study branch {node_id} was deleted.")
        if not isinstance(text, str):
            raise ValueError("Study annotation must be text.")
        self._nodes[node_id] = replace(node, annotation=text)

    def node_by_id(self, node_id: int) -> StudyNode:
        """Dereference a persistent ID, even if the branch is hidden from normal browsing."""
        if type(node_id) is not int or not 0 <= node_id < len(self._nodes):
            raise ValueError(f"Unknown study node: {node_id!r}.")
        return self._nodes[node_id]

    def can_retire_branch(self, node_id: int) -> bool:
        return (type(node_id) is int and self._mainline_count <= node_id < len(self._nodes)
                and node_id not in self._retired_nodes)

    def is_retired(self, node_id: int) -> bool:
        return self.node_by_id(node_id).node_id in self._retired_nodes

    def branch_subtree(self, node_id: int) -> frozenset[int]:
        """IDs of the visible branch and its visible descendants."""
        if not self.can_retire_branch(node_id):
            raise ValueError(f"Study node {node_id!r} is not a visible branch.")
        return self._subtree(node_id, retired=False)

    def restorable_subtree(self, node_id: int) -> frozenset[int]:
        """A hidden subtree can be restored once its parent is visible."""
        node = self.node_by_id(node_id)
        if node_id not in self._retired_nodes or node.parent_id in self._retired_nodes:
            raise ValueError(f"Study node {node_id!r} is not the root of a deleted branch.")
        return self._subtree(node_id, retired=True)

    def _subtree(self, node_id: int, *, retired: bool) -> frozenset[int]:
        found = {node_id}
        for node in self._nodes[node_id + 1:]:
            if node.parent_id in found and (node.node_id in self._retired_nodes) == retired:
                found.add(node.node_id)
        return frozenset(found)

    def restore_branch(self, node_id: int, *, descendants: bool) -> StudyNode:
        subtree = self.restorable_subtree(node_id)
        self._retired_nodes.difference_update(subtree if descendants else (node_id,))
        return self.select_node(node_id)

    def retire_branch(self, node_id: int) -> None:
        """Hide a branch subtree while preserving all IDs, positions and annotations."""
        retired = self.branch_subtree(node_id)
        parent = self.node_by_id(node_id).parent_id
        assert parent is not None
        self._retired_nodes.update(retired)
        if self._selected_node_id in retired:
            self.select_node(parent)
        elif not retired.isdisjoint(self._history_line):
            self._history_line = tuple(identity for identity in self._history_line if identity not in retired)

    def restore_retired_branches(self, root_ids: tuple[int, ...]) -> None:
        """Apply saved tombstones after all historical moves and annotations have been replayed."""
        roots = set(root_ids)
        if self._retired_nodes or len(roots) != len(root_ids) or any(not self.can_retire_branch(i) for i in roots):
            raise ValueError("Invalid retired study branch IDs.")
        retired = set()
        for node in self._nodes[self._mainline_count:]:
            if node.parent_id in retired:
                if node.node_id in roots:
                    raise ValueError("Retired study roots must not overlap.")
                retired.add(node.node_id)
            elif node.node_id in roots:
                retired.add(node.node_id)
        if self._selected_node_id in retired or not retired.isdisjoint(self._history_line):
            raise ValueError("Restore study tombstones before selecting a saved branch.")
        self._retired_nodes = retired

    def preview_move(self, coordinate: Coordinate) -> Position:
        """Preview a legal placement from the selected position, applying forced passes."""
        return self.preview_line((coordinate,))

    def preview_line(self, moves: tuple[Coordinate, ...]) -> Position:
        """Stage a legal continuation, displaying initially only its first move."""
        self.clear_preview()
        if not moves:
            raise ValueError("A preview needs at least one move.")
        parent = self.selected_node
        staged = []
        for node_id, coordinate in enumerate(moves, len(self._nodes)):
            before = resolve_turn(parent.position)
            if before.result is not None:
                raise ValueError("Cannot play a candidate from a terminal study position.")
            position, move = apply_move(before.position, coordinate)
            after = resolve_turn(position)
            parent = StudyNode(
                node_id, parent.node_id, after.position,
                move=move.coordinate, passed=after.passed, result=after.result,
            )
            staged.append(parent)
        self._preview_line = tuple(staged)
        self._preview = staged[0]
        return self._preview.position

    def advance_preview(self) -> bool:
        step, total = self.preview_progress
        if step == total:
            return False
        self._preview = self._preview_line[step]
        return True

    @property
    def preview_progress(self) -> tuple[int, int]:
        """Current staged placement and length. Zero is the selected position."""
        step = 0 if self._preview is None else self._preview.node_id - len(self._nodes) + 1
        return step, len(self._preview_line)

    def retreat_preview(self) -> bool:
        """Step backward through staged positions without touching the study tree."""
        step, _ = self.preview_progress
        if not step:
            return False
        self._preview = self._preview_line[step - 2] if step > 1 else None
        return True

    def clear_preview(self) -> None:
        self._preview = None
        self._preview_line = ()

    def create_branch(self) -> StudyNode:
        """Keep the current preview as a new branch and select its node."""
        preview = self._preview
        if preview is None:
            raise ValueError("Preview a candidate before creating a branch.")
        self._nodes.extend(self._preview_line[:preview.node_id - len(self._nodes) + 1])
        return self.select_node(preview.node_id)

    def return_to_mainline(self) -> StudyNode:
        """Select the mainline ancestor of the displayed branch."""
        node = self.selected_node
        while node.parent_id is not None and node.node_id >= self._mainline_count:
            node = self._nodes[node.parent_id]
        return self.select_node(node.node_id)
