"""Narrative preprocessor for nbconvert exporting."""

__author__ = "Bill Riehl <wjriehl@lbl.gov>"

from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import nbformat
from installed_clients.NarrativeMethodStoreClient import NarrativeMethodStore
from nbconvert.preprocessors import Preprocessor
from nbformat import NotebookNode

from StaticNarrative.exporter.app_processor import AppProcessor
from StaticNarrative.exporter.icon_util import get_icon
from StaticNarrative.exporter.processor_util import get_authors
from StaticNarrative.upa import deserialize


class NarrativePreprocessor(Preprocessor):
    """Narrative preprocessor class."""

    def __init__(
        self: "NarrativePreprocessor", config: dict[str, Any] | None = None, **kw: dict[str, Any]
    ) -> None:
        """Init the narrative preprocessor."""
        super().__init__(config=config, **kw)
        self.host = self.config.narrative_session.host
        base_path = self.config.narrative_session.base_path
        self.style_file = Path(base_path) / "static" / "styles" / "static_narrative.css"
        self.icon_style_file = Path(base_path) / "static" / "styles" / "kbase_icons.css"
        self.assets_base_url = self.config.narrative_session.assets_base_url
        self.assets_version = self.config.narrative_session.assets_version
        self.narrative_ref = self.config.narrative_session.narrative_ref
        self.ws_client = self.config.narrative_session.ws_client
        self.app_processor = AppProcessor(
            self.ws_client,
            self.config.narrative_session,
        )

    def _prefetch_reports(self: "NarrativePreprocessor", nb: NotebookNode) -> None:
        """Batch-fetch all report objects referenced by app cells.

        Narratives with many completed app cells would otherwise trigger one
        sequential Workspace.get_objects2 call per cell inside build_report_view_data,
        making export O(N) in round-trips. This collects every unique report_ref not
        already in indexed_data and fetches them all in one call, reducing N WS
        round-trips to 1 (or a small number of chunked calls).
        """
        indexed_data = self.config.narrative_session.indexed_data
        seen: set[str] = set()

        for cell in nb.cells:
            kb_meta = cell.metadata.get("kbase", {})
            if kb_meta.get("type") != "app" or "appCell" not in kb_meta:
                continue
            exec_state = kb_meta["appCell"].get("exec", {})
            job_state = exec_state.get("jobState", {})
            # mirrors the result-extraction logic in app_processor.py
            if "result" in job_state:
                result = job_state["result"]
            elif "job_output" in job_state:
                result = job_state["job_output"].get("result")
            else:
                continue
            if isinstance(result, list):
                result = result[0] if result else None
            if not isinstance(result, dict):
                continue
            report_ref = result.get("report_ref")
            if report_ref and report_ref not in indexed_data and report_ref not in seen:
                seen.add(report_ref)

        if not seen:
            return

        refs = list(seen)
        chunk_size = 50
        for i in range(0, len(refs), chunk_size):
            chunk = refs[i : i + chunk_size]
            try:
                result = self.ws_client.get_objects2({"objects": [{"ref": r} for r in chunk]})
                for j, obj_data in enumerate(result["data"]):
                    indexed_data[chunk[j]] = {"data": obj_data["data"]}
            except Exception:
                pass  # fall back to per-cell fetching for this chunk

        # Phase 2: batch-fetch object info for objects created by those reports.
        # get_created_objects_from_report calls get_object_info3 per-report for created
        # objects not already in indexed_data, adding another O(N) round-trip layer.
        # Collect all such refs now and fetch them in one call.
        created_refs: list[str] = []
        for ref in seen:
            if ref not in indexed_data or "data" not in indexed_data[ref]:
                continue
            for obj in indexed_data[ref]["data"].get("objects_created") or []:
                obj_ref = obj.get("ref")
                if obj_ref and obj_ref not in indexed_data:
                    created_refs.append(obj_ref)

        for i in range(0, len(created_refs), chunk_size):
            chunk = created_refs[i : i + chunk_size]
            try:
                info_result = self.ws_client.get_object_info3(
                    {"objects": [{"ref": r} for r in chunk], "ignoreErrors": 1}
                )
                if info_result and "infos" in info_result:
                    for j, obj_info in enumerate(info_result["infos"]):
                        # Store under the original ref so get_created_objects_from_report
                        # finds it via o["ref"] without an extra WS call.
                        if obj_info:
                            indexed_data[chunk[j]] = {"object_info": obj_info}
                        else:
                            indexed_data[chunk[j]] = None
            except Exception:
                pass

    def preprocess(
        self: "NarrativePreprocessor", nb: NotebookNode, resources: dict[str, Any]
    ) -> tuple[Any, dict[str, Any]]:
        """Preprocessing to apply before starting the real processing."""
        self._prefetch_reports(nb)
        (nb, resources) = super().preprocess(nb, resources)

        app_meta = self._get_app_metadata(nb, self.config.narrative_session.nms_url)
        data_types = ", ".join(sorted(self.config.narrative_session.data_types))
        ws_id = self.narrative_ref.wsid

        # Get some more stuff to show in the page into resources
        if "kbase" not in resources:
            resources["kbase"] = {}
        resources["kbase"].update(
            {
                "title": nb["metadata"]["name"],
                "host": self.host,
                "creator": nb["metadata"]["creator"],
                "narrative_link": f"{self.host}/narrative/{ws_id}",
                "authors": get_authors(
                    self.ws_client,
                    self.config.narrative_session,
                    ws_id,
                ),
                "service_wizard_url": self.config.narrative_session.service_wizard_url,
                "script_bundle_url": self.assets_base_url
                + "/js/"
                + self.assets_version
                + "/staticNarrativeBundle.js",
                "datestamp": datetime.now().strftime("%B %d, %Y").replace(" 0", " "),
                "logo_url": self.assets_base_url + "/images/kbase-logos/logo-icon-46-46.png",
                "app_citations": app_meta["citations"],
                "meta_keywords": f"{app_meta['meta']}, {data_types}",
                "meta_description": f"A KBase Narrative that uses these Apps: {app_meta['meta']}",
            }
        )

        if "inlining" not in resources:
            resources["inlining"] = {}
        if "css" not in resources["inlining"]:
            resources["inlining"]["css"] = []
        with self.style_file.open() as css:
            resources["inlining"]["css"].append(css.read())
        with self.icon_style_file.open() as icons:
            icons_file = self.icons_font_css() + icons.read()
            resources["inlining"]["css"].append(icons_file)

        return nb, resources

    def _get_app_metadata(
        self: "NarrativePreprocessor", nb: NotebookNode, nms_url: str
    ) -> dict[str, str | list[dict[str, str | dict[str, str]]]]:
        """Returns a structure containing app metadata and citations.

        {
            meta: str,
            citations: [{
                heading: "Released Apps" (some readable str, not just "dev"),
                app_list: {
                    app_name_1: [{
                        link: 'some link',
                        display_text: 'publication_text'
                    }],
                    app_name_2: [{
                        link: 'some other link',
                        display_text: 'other publication'
                    }]
                }
            }]
        }
        """
        # will be tag -> app_id
        apps = defaultdict(set)
        for cell in nb.cells:
            if "kbase" in cell.metadata:
                kb_meta = cell.metadata.get("kbase", {})
                if kb_meta.get("type") == "app" and "app" in kb_meta:
                    apps[kb_meta["app"].get("tag", "dev")].add(kb_meta["app"]["id"])

        citations = defaultdict(dict)
        app_names = set()  # the "metadata" is just a list of unique app names.
        nms = NarrativeMethodStore(url=nms_url)
        for tag in apps:
            nms_inputs = {"ids": list(apps[tag]), "tag": tag}

            try:
                app_infos = nms.get_method_full_info(nms_inputs) or []
            except Exception:
                app_infos = []
            for info in app_infos:
                app_names.add(info["name"])
                if "publications" in info:
                    citations[tag][info["name"]] = info["publications"]

        tag_map = {
            "release": "Released Apps",
            "beta": "Apps in Beta",
            "dev": "Apps in development",
        }
        parsed_citations = [
            {"heading": tag_map[tag], "app_list": citations[tag]}
            for tag in tag_map
            if tag in citations
        ]
        return {"citations": parsed_citations, "meta": ", ".join(sorted(app_names))}

    def icons_font_css(self: "NarrativePreprocessor") -> str:
        """Generates the icon font loading css chunk."""
        font_url = self.assets_base_url + "/fonts/" + self.assets_version + "/kbase-icons"
        return (
            "@font-face {\n"
            '    font-family: "kbase-icons";\n'
            f'    src:url("{font_url}.eot");\n'
            f'    src:url("{font_url}.eot?#iefix") format("embedded-opentype"),\n'
            f'        url("{font_url}.woff") format("woff"),\n'
            f'        url("{font_url}.ttf") format("truetype"),\n'
            f'        url("{font_url}.svg#kbase-icons") format("svg");\n'
            "    font-weight: normal;\n"
            "    font-style: normal;\n"
            "}\n"
        )

    def _get_data_cell_ref(
        self: "NarrativePreprocessor",
        meta: dict[str, Any],
        ws_id: str | int | None = None,
    ) -> str | None:
        """Returns the object reference inside a data cell, if present.

        If not present, or not creatable from the metadata, returns None.
        If there's an upas set, use that, and cast it to the current workspace
            (and verify the object is there?)
        Otherwise, if there's "objectInfo", use that.
        """
        if "dataCell" not in meta:
            return None
        meta = meta["dataCell"]
        ref = None
        if "upas" in meta and ws_id is not None:
            # "upas" may be doubly-nested so check for another "upas" key
            upas_values = meta["upas"]["upas"] if "upas" in meta["upas"] else meta["upas"].values()
            refs = [deserialize(u, ws_id) for u in upas_values]
            ref = refs[0]
        elif "objectInfo" in meta:
            obj_info = meta["objectInfo"]
            if "ref" in obj_info:
                ref = obj_info["ref"]
            elif ("ws_id" in obj_info or "wsid" in obj_info) and "id" in obj_info:
                ref = f"{obj_info.get('ws_id', obj_info.get('wsid'))}/{obj_info['id']}"
                if "version" in obj_info:
                    ref = f"{ref}/{obj_info['version']}"
        return ref

    def preprocess_cell(
        self: "NarrativePreprocessor",
        cell: nbformat.notebooknode.NotebookNode,
        resources: dict[str, Any],
        index: int,
    ) -> tuple[object, dict[str, Any]]:
        """Preprocess cell metadata."""
        ws_id = self.narrative_ref.wsid

        if "kbase" in cell.metadata:
            kb_meta = cell.metadata.get("kbase", {})
            kb_info = {
                "type": kb_meta.get("type"),
                "idx": index,
                "attributes": kb_meta.get("attributes", {}),
                "icon": get_icon(self.config, kb_meta),
            }
            if kb_info["type"] == "app":
                kb_info.update(self.app_processor.process(kb_info, kb_meta))
                kb_info["external_link"] = self.host + kb_info["app"]["catalog_url"]
            elif kb_info["type"] == "data":
                ref = self._get_data_cell_ref(kb_meta, ws_id)
                if ref is not None:
                    kb_info["external_link"] = f"{self.host}/#dataview/{ref}"
        else:
            kb_info = {"type": "nonkb"}
        cell.metadata["kbase"] = kb_info
        if "kbase" not in resources:
            resources["kbase"] = {}
        if "cells" not in resources["kbase"]:
            resources["kbase"]["cells"] = {}
        resources["kbase"]["cells"][index] = cell.metadata.get("kbase")
        return cell, resources
