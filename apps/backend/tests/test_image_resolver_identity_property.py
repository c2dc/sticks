"""Properties 5 and 6: image ranking by software identity (pure, no database).

A fake session replays catalog rows through ``execute().scalars().all()``, so the real
``ImageResolver.resolve_candidates`` ranking runs without a database.

**Validates: Requirements 3.3, 3.4, 3.5**
"""

from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.environment.image_resolver import ImageNeed, ImageResolver

_NEED_PORTS = (80,)
_PORTS = {"covers": [80, 443], "unknown": None, "misses": [22]}
_COVERAGE_RANK = {"covers": 0, "unknown": 1, "misses": 2}
_VERSION = {"fit": "1.18", "none": None, "wrong": "9.9"}
_VERSION_RANK = {"fit": 0, "none": 1, "wrong": 2}
_IDENTITY_RANK = {"column": 0, "name": 1, "other": 2}


class _FakeSession:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = sorted(rows, key=lambda r: r.image)  # the query orders by image

    def execute(self, *_a, **_k):  # noqa: ANN002, ANN003
        return self

    def scalars(self):  # noqa: ANN201
        return self

    def all(self):  # noqa: ANN201
        return list(self._rows)


def _row(image, ports=None, identity=None, services=(), state=None) -> SimpleNamespace:
    return SimpleNamespace(
        image=image,
        target_os="linux",
        ports=ports,
        ports_source=None,
        port_services=list(services),
        software_identity=identity,
        enrichment_state=state,
    )


def _candidates(rows, need, limit=50):
    return ImageResolver(_FakeSession(rows)).resolve_candidates(need, limit)


_SPEC = st.tuples(
    st.sampled_from(sorted(_IDENTITY_RANK)),
    st.sampled_from(sorted(_VERSION)),
    st.sampled_from(sorted(_PORTS)),
)


@settings(max_examples=10, deadline=None)
@given(specs=st.lists(_SPEC, min_size=1, max_size=8), with_version=st.booleans())
def test_ranking_is_identity_then_version_then_port(specs, with_version) -> None:
    """Identity outranks version outranks port; a port miss alone never rejects."""
    rows, meta = [], {}
    for i, (identity, version, ports) in enumerate(specs):
        if identity == "column":
            image, ident = f"lab/c{i}", [{"name": "nginx", "version": _VERSION[version]}]
        elif identity == "name":
            image, ident = f"nginx/n{i}", []
        else:
            image, ident = f"lab/x{i}", [{"name": "apache"}]
        rows.append(_row(image, ports=_PORTS[ports], identity=ident))
        meta[image] = (identity, version, ports)
    need = ImageNeed(
        target_os="linux",
        ports=_NEED_PORTS,
        software_identity=("nginx",),
        software_version="1.18" if with_version else None,
    )

    def key(image):  # noqa: ANN001, ANN202
        identity, version, ports = meta[image]
        # A name-matched row has no version entry, so its version rank is "unknown".
        version_rank = _VERSION_RANK["none" if identity == "name" else version]
        return (
            _IDENTITY_RANK[identity],
            version_rank if with_version else 0,
            _COVERAGE_RANK[ports],
        )

    expected = {
        image
        for image, (identity, version, ports) in meta.items()
        if identity != "other"
        and not (
            with_version
            and identity == "column"
            and (version == "wrong" or ports == "misses")
        )
        and not (with_version and identity == "name" and ports == "misses")
    }
    result = [c.image for c in _candidates(rows, need)]
    assert set(result) == expected
    keys = [key(image) for image in result]
    assert keys == sorted(keys)


_LEGACY_ROW = st.fixed_dictionaries(
    {
        "ports": st.sampled_from([None, [80], [22], [80, 22]]),
        "services": st.sampled_from([(), ("nginx",), ("ssh",)]),
        "state": st.sampled_from([None, "unavailable"]),
        "identity": st.sampled_from([None, [], [{"name": "nginx", "version": "1.18"}]]),
    }
)


@settings(max_examples=10, deadline=None)
@given(
    rows=st.lists(_LEGACY_ROW, min_size=1, max_size=6),
    need_ports=st.sampled_from([(), (80,)]),
    need_services=st.sampled_from([(), ("nginx",)]),
    blank_identity=st.sampled_from([(), ("",), ("  ",)]),
)
def test_no_identity_keeps_port_and_service_resolution(
    rows, need_ports, need_services, blank_identity
) -> None:
    """Without a usable identity the result equals the port/services-based ranking."""
    catalog = [
        _row(f"lab/img{i}", r["ports"], r["identity"], r["services"], r["state"])
        for i, r in enumerate(rows)
    ]
    need = ImageNeed(
        target_os="linux",
        ports=need_ports,
        services=need_services,
        role_key="nginx",
        software_identity=blank_identity,
    )
    ordered = sorted(catalog, key=lambda r: r.image)
    if need_ports:

        def coverage(r):  # noqa: ANN001, ANN202
            if r.ports is None:
                return 1
            return 0 if set(need_ports) <= set(r.ports) else 2

        admitted = [r for r in ordered if r.enrichment_state != "unavailable" and coverage(r) != 2]
        expected = sorted(
            admitted,
            key=lambda r: (
                coverage(r),
                not set(need_services) <= set(r.port_services),
                "nginx" not in r.image.replace("/", " ").split(),
                r.image,
            ),
        )
    elif need_services:
        covering = [r for r in ordered if set(need_services) <= set(r.port_services)]
        expected = covering or [ordered[0]]
    else:
        expected = ordered
    result = [c.image for c in _candidates(catalog, need, limit=4)]
    assert result == [r.image for r in expected][:4]
