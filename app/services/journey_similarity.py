"""Ordered sequence comparison for cohort journeys."""
from dataclasses import dataclass
from heapq import heapify, heappop, heappush

Page = tuple[str, str]
Signature = tuple[Page, ...]
MAX_EDIT_CELLS = 5_000_000
# Compare integer percentages so a journey exactly on the cutoff is included.
DEVIATION_PERCENT = 30


class SimilarityRangeTooLarge(Exception):
    pass


@dataclass(frozen=True)
class SignatureSupport:
    journeys: int
    accounts: frozenset[int]
    guests: int


@dataclass(frozen=True)
class SimilarityGroup:
    representative: Signature
    deviations: dict[Signature, float]


def _edit_row(left: Page, right: Signature, previous: list[int], index: int) -> list[int]:
    row = [index]
    for column, page in enumerate(right, 1):
        row.append(min(row[-1] + 1, previous[column] + 1, previous[column - 1] + (left != page)))
    return row


def edit_distance(left: Signature, right: Signature) -> int:
    previous = list(range(len(right) + 1))
    for index, page in enumerate(left, 1):
        previous = _edit_row(page, right, previous, index)
    return previous[-1]


def align(reference: Signature, variant: Signature) -> tuple[int | None, ...]:
    """Suppress substitutions and align only identical steps along an optimal edit path."""
    if reference == variant:
        return tuple(range(len(reference)))
    matrix = [list(range(len(variant) + 1))]
    for index, page in enumerate(reference, 1):
        matrix.append(_edit_row(page, variant, matrix[-1], index))
    mapped: list[int | None] = [None] * len(reference)
    i, j = len(reference), len(variant)
    while i and j:
        if reference[i - 1] == variant[j - 1] and matrix[i][j] == matrix[i - 1][j - 1]:
            mapped[i - 1] = j - 1
            i, j = i - 1, j - 1
        elif matrix[i][j] == matrix[i - 1][j - 1] + 1:
            i, j = i - 1, j - 1
        elif matrix[i][j] == matrix[i][j - 1] + 1:
            j -= 1
        else:
            i -= 1
    return tuple(mapped)


def similar_groups(by_cohort: dict[str | None, dict[Signature, SignatureSupport]]) -> dict[str | None, list[SimilarityGroup]]:
    """Partition each cohort by the strongest remaining real representative's neighbourhood.

    Similarity is always measured directly to the representative. Two journeys can
    share a representative without meeting the cutoff against one another.
    """
    remaining_budget = MAX_EDIT_CELLS
    results = {}
    for cohort, support in by_cohort.items():
        signatures = sorted(support, key=lambda route: (len(route), route))
        neighbours = {signature: {signature: 0.0} for signature in signatures}
        for index, left in enumerate(signatures):
            for right_index in range(index + 1, len(signatures)):
                right = signatures[right_index]
                longest = len(right)
                if (longest - len(left)) * 100 > DEVIATION_PERCENT * longest:
                    break
                remaining_budget -= len(left) * longest
                if remaining_budget < 0:
                    raise SimilarityRangeTooLarge
                distance = edit_distance(left, right)
                if distance * 100 <= DEVIATION_PERCENT * longest:
                    fraction = distance / longest
                    neighbours[left][right] = neighbours[right][left] = fraction

        remaining = set(signatures)
        groups = []
        def rank(signature):
            matches = remaining.intersection(neighbours[signature])
            journeys = sum(support[member].journeys for member in matches)
            accounts = set().union(*(support[member].accounts for member in matches))
            actors = len(accounts) + sum(support[member].guests for member in matches)
            average = sum(neighbours[signature][member] * support[member].journeys for member in sorted(matches)) / journeys
            return actors < 2, -journeys, -actors, average, -support[signature].journeys, signature

        candidates = [rank(signature) for signature in signatures]
        heapify(candidates)
        while candidates:
            previous_rank = heappop(candidates)
            representative = previous_rank[-1]
            if representative not in remaining:
                continue
            current_rank = rank(representative)
            # Removing a neighbour can only worsen rank because support is compared before deviation.
            if current_rank != previous_rank:
                heappush(candidates, current_rank)
                continue
            if current_rank[0]:
                break
            members = remaining.intersection(neighbours[representative])
            groups.append(SimilarityGroup(representative, {
                member: neighbours[representative][member] for member in sorted(members),
            }))
            remaining.difference_update(members)
        results[cohort] = groups
    return results
