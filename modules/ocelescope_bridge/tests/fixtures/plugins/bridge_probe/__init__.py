"""A small Ocelescope plugin that exercises every bridge path in the tests."""

from typing import Annotated, Literal

from ocelescope import (
    COMPUTED_SELECTION,
    OCEL,
    OCEL_FIELD,
    SLIDER_FIELD,
    DotVis,
    Graph,
    GraphEdge,
    GraphNode,
    ObjectTypeFilter,
    OCELAnnotation,
    Plotly,
    Plugin,
    PluginInput,
    Resource,
    ResourceAnnotation,
    SVGVis,
    TableColumn,
    TableViz,
    plugin_method,
)
from pydantic import BaseModel


class Counts(Resource):
    label = "Activity counts"
    description = "Events per activity"
    counts: dict[str, int]

    def visualize(self) -> TableViz:
        return TableViz(
            columns=[TableColumn(id="activity"), TableColumn(id="n", data_type="number")],
            rows=[{"activity": a, "n": n} for a, n in sorted(self.counts.items())],
        )


class Chain(Resource):
    label = "Activity chain"
    activities: list[str]

    def visualize(self) -> Graph:
        nodes = [GraphNode(id=a, label=a, shape="rectangle") for a in self.activities]
        edges = [
            GraphEdge(source=a, target=b, end_arrow="triangle")
            for a, b in zip(self.activities, self.activities[1:], strict=False)
        ]
        return Graph(nodes=nodes, edges=edges)


class Picture(Resource):
    label = "Picture"
    kind: Literal["svg", "dot"]

    def visualize(self):
        if self.kind == "svg":
            return SVGVis(svg='<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>')
        return DotVis(dot_str="digraph { a -> b }")


class Chart(Resource):
    label = "Chart"
    counts: dict[str, int]

    def visualize(self) -> Plotly:
        import plotly.express as px

        return Plotly(
            figure=px.bar(x=list(self.counts), y=list(self.counts.values()), title="Counts")
        )


class NoVis(Resource):
    label = "Raw"
    value: int


class ByType(BaseModel):
    object_type: str = COMPUTED_SELECTION(provider="types", title="Object type")
    activity: str = COMPUTED_SELECTION(provider="acts_of_type", depends_on=["object_type"])


class CountInput(PluginInput):
    object_types: list[str] = OCEL_FIELD(
        field_type="object_type", ocel_id="ocel", title="Object types"
    )
    top: int = SLIDER_FIELD(min=1, max=50, default=10, title="Top")

    @staticmethod
    def types(ocel: OCEL):
        return ocel.objects.types


class PickInput(PluginInput):
    pick: ByType

    @staticmethod
    def types(ocel: OCEL):
        return ocel.objects.types

    @staticmethod
    def acts_of_type(ocel: OCEL, input: dict):
        ot = input["pick"]["object_type"]
        df = ocel.e2o.df
        return sorted(df[df["ocel:type"] == ot]["ocel:activity"].unique().tolist())


class BridgeProbe(Plugin):
    label = "Bridge probe"
    description = "Exercises the MATE Ocelescope bridge"
    version = "0.1.0"

    @plugin_method(label="Count activities")
    def count(
        self, ocel: Annotated[OCEL, OCELAnnotation(label="Log")], input: CountInput
    ) -> Counts:
        filtered = ocel.filter([ObjectTypeFilter(object_types=input.object_types, mode="include")])
        vc = filtered.events.df["ocel:activity"].value_counts().head(input.top)
        return Counts(counts={str(k): int(v) for k, v in vc.items()})

    @plugin_method(label="Chain from counts")
    def chain(
        self, counts: Annotated[Counts, ResourceAnnotation(label="Counts")]
    ) -> tuple[Chain, Picture, Picture, NoVis]:
        order = sorted(counts.counts, key=counts.counts.get, reverse=True)
        return (
            Chain(activities=order),
            Picture(kind="svg"),
            Picture(kind="dot"),
            NoVis(value=len(order)),
        )

    @plugin_method(label="Merge chains")
    def merge(self, chains: Annotated[list[Chain], ResourceAnnotation(label="Chains")]) -> Chain:
        return Chain(activities=[a for c in chains for a in c.activities])

    @plugin_method(label="Filter log")
    def filter_log(
        self, ocel: Annotated[OCEL, OCELAnnotation(label="Log")], input: PickInput
    ) -> OCEL:
        return ocel.filter(
            [ObjectTypeFilter(object_types=[input.pick.object_type], mode="include")]
        )

    @plugin_method(label="Chart")
    def chart(self, ocel: Annotated[OCEL, OCELAnnotation(label="Log")]) -> Chart:
        vc = ocel.events.df["ocel:activity"].value_counts()
        return Chart(counts={str(k): int(v) for k, v in vc.items()})

    @plugin_method(label="Boom")
    def boom(self, ocel: Annotated[OCEL, OCELAnnotation(label="Log")]) -> Counts:
        raise RuntimeError("plugin exploded")
