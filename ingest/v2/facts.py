"""Retain native observations and relationship claims before identity resolution."""

from collections import Counter
import csv
import hashlib
from pathlib import Path

from .identity import calendar, canonical, checksum, identifier, key, normalise, postcode
from .products import PRODUCTS, PROVIDER_FIELDS, SEEDS, properties, read_product

PUBLISHERS = dict(ods="NHS England", cqc="Care Quality Commission", ciw="Care Inspectorate Wales",
                  care_inspectorate="Care Inspectorate", phs="Public Health Scotland", rqia="RQIA",
                  maintained="Maintained Northern Ireland hospital list")
PROVIDERS = {"cqc": ("provider_id","cqc_provider"), "ciw": ("provider_urn","ciw_provider"),
             "care_inspectorate": ("provider_id","care_inspectorate_provider")}
ATTRIBUTES = set("role primary_role service_subtype primary_category care_home sector category practice_type combined_service combined_case checked_on council_name local_authority local_authority_name region_name provider_type provider_ownership health_board_name council_code conditions_code".split())
ADDRESSES = ("address_1","address_2","address_3","town","postcode","country_name","uprn","address_text")
ADDRESS_COLS = ("address_line_1","address_line_2","address_line_3","town","postcode","country_name","uprn","address_text")
RULE = "register-interpretation-1"


def native(namespace, value):
    return key("sr1", namespace, identifier(namespace,value))


def text(value):
    return value if value and value.strip() else None


def category(product, kind, row, mapping):
    if kind == "organisation":
        return None
    if kind == "practice":
        return "gp"
    label = row.get("service_type") or row.get("category") or row.get("primary_category") or ""
    if row.get("care_home") == "Y":
        return "care_home"
    mapped = mapping.get((product.split("/")[0],label))
    if mapped and mapped != "other":
        return mapped
    if product in ("phs/hospitals","maintained/ni_hsc_hospitals") or "HOSPITAL" in (normalise(label + " " + (row.get("name") or "")) or ""):
        return "hospital"
    if label.lower().startswith("gp") or "general practice" in label.lower():
        return "gp"
    if "community based adult social care" in label.lower():
        return "home_care"
    return "other"


class Facts:
    def __init__(self, writer, evaluation):
        self.w = writer
        self.evaluation = evaluation
        self.records = set()
        self.coverage = []
        self.seen_assertions = set()
        self.observations = {}
        with (SEEDS/"service_type_map.csv").open() as handle:
            self.categories = {(r["source"],r["category"]):r["service_type"].replace(" ","_")
                               for r in csv.DictReader(handle)}

    def record(self, ns, value, anchor=None, field=None):
        derived = anchor is not None
        code = None if derived else identifier(ns,value)
        norm = normalise(value) if derived else None
        rid = key("sr1", ns, anchor, field, norm) if derived else native(ns,value)
        if rid not in self.records:
            self.records.add(rid)
            self.w.add("source_record", source_record_id=rid, record_namespace=ns,
                       native_identifier=None if derived else value, canonical_identifier=code,
                       identity_basis="derived_endpoint" if derived else "native",
                       anchor_record_id=anchor, derived_identity_key=norm)
        return rid

    def observe(self, rid, ns, row, id_field, kind, origin="independent_record"):
        primary = "provider_name" if origin == "embedded_endpoint" else "name"
        dates = {"legal_start":"legal_start_date","legal_end":"legal_end_date",
                 "registered_on":"registration_start_date","valid_from":"registration_start_date",
                 "valid_to":"registration_end_date","provider_registered_on":"registration_start_date"}
        scalar = {target:calendar(row[k]) for k,target in dates.items() if text(row.get(k))}
        label = next((row[k] for k in ("service_type","category","primary_category","provider_type") if text(row.get(k))), None)
        status = text(row.get("status")) or text(row.get("dormant"))
        past = ("deactivated" in self.product or row.get("dormant") == "Y" or
                (status or "").upper() in ("CLOSED","INACTIVE") or
                any(v and v <= self.evaluation for k,v in scalar.items() if k.endswith("end_date")))
        future = any(v and v > self.evaluation for k,v in scalar.items() if k.endswith("start_date"))
        active = not (past or future)
        mapped = category(self.product, kind, row, self.categories)
        names = [(k,typ,row[k]) for k,typ in [(primary,"primary"),("alternative","alternative"),
                 ("brand_name","brand"),("known_as","known_as")] if text(row.get(k))]
        ids = [(k,issuer,row[k],role) for k,issuer,role in [
            (id_field,ns,"native_id"),("ods_code","ods","same_record_cross_reference"),
            ("company_number","uk_companies_house","legal_registration"),
            ("charity_number",ns+"_charity_unspecified","other")] if text(row.get(k))]
        addr = {k:text(row.get(k)) for k in ADDRESSES}
        role = "provider_contact" if kind == "organisation" else "service_location"
        field = "provider_address" if role == "provider_contact" else "service_address"
        attrs = [(k,row[k]) for k in sorted(row) if k in ATTRIBUTES or k in dates or k in
                 ("operator","commissioner","health_board_code","provider_field")]
        content = [ns, row.get(id_field), [row.get(k) for k in ("role","service_type","category","primary_category","status","dormant")],
                   sorted(names), sorted(ids), [[role,field,*addr.values()]] if any(addr.values()) else [], attrs]
        oid = key("so1",rid,self.edition,checksum(content))
        if oid in self.observations:
            self.observations[oid] += 1
            return oid
        self.observations[oid] = 1
        self.w.add("source_observation", source_observation_id=oid, source_record_id=rid,
                   source_edition_id=self.edition,observation_origin=origin,source_locator=self.locator,
                   occurrence_count=1,record_kind=kind,native_class_code=text(row.get("role")),
                   native_class_label=label,native_status=status,record_state="active" if active else "inactive",
                   state_basis="explicit" if status or past and "deactivated" not in self.product else "product_scope",
                   service_category=mapped,service_category_rule="service-category-1" if mapped else None, **scalar)
        for k,typ,value in names:
            self.w.add("source_name",source_name_id=key("sn1",oid,k,"0",value),source_observation_id=oid,
                       source_field=k,name_kind=typ,ordinal=0,name_text=value,name_normalised=normalise(value),
                       normalisation_version="name-norm-1")
        for k,issuer,value,typ in ids:
            self.w.add("source_identifier",source_identifier_id=key("si1",oid,k,issuer,value,typ),
                       source_observation_id=oid,source_field=k,identifier_system=issuer,identifier_value=value,
                       identifier_canonical=identifier(issuer,value),identifier_role=typ,claim_basis="source_asserted")
        if any(addr.values()):
            compact = postcode(addr["postcode"])
            pc_state = "usable_shape" if compact else "invalid" if addr["postcode"] else "missing"
            self.w.add("source_address",source_address_id=key("sa1",oid,role,field,"0"),
                       source_observation_id=oid,source_field=field,address_role=role,ordinal=0,
                       **dict(zip(ADDRESS_COLS,addr.values())),postcode_compact=compact,postcode_status=pc_state,
                       postcode_lookup_outcome="not_attempted" if compact else pc_state,
                       postcode_lookup_rule="nspl-1")
        for k,value in attrs:
            self.w.add("source_attribute",source_attribute_id=key("st1",oid,k,"0"),
                       source_observation_id=oid,source_field=k,attribute_key=k,ordinal=0,value_type="text",
                       value_text=text(value),value_presence="value" if text(value) else "supplied_blank")
        return oid

    def relationship(self, rid, oid, target, field, code, meaning, target_obs=None, single=False, ended=False):
        bucket = key("ac1","endpoint-field-bucket-1",self.product,rid,target,code,field)
        aid = key("as1",self.edition,rid,target,field,code,oid,target_obs)
        if aid in self.seen_assertions:
            return
        self.seen_assertions.add(aid)
        self.w.add("source_relationship",assertion_id=aid,source_edition_id=self.edition,subject_record_id=rid,
                   target_record_id=target,subject_observation_id=oid,target_observation_id=target_obs,
                   assertion_comparison_key=bucket,assertion_comparison_scheme="endpoint-field-bucket-1",
                   source_field_key=key("fs1",self.product,rid,field) if single else None,
                   source_field=field,native_relation_code=code,assertion_state="inactive" if ended else "active",
                   state_basis="product_scope",source_locator=self.locator,interpretation_kind=meaning,
                   interpretation_rule=RULE)

    def product_rows(self, root, product, cache):
        self.product = product
        self.observations.clear()
        self.seen_assertions.clear()
        id_field, ns, kind, country = properties(product)
        prefix = product.split("/")[0]
        # Spool only approved fields. Physical order is useful provenance, outside content identity.
        path = cache / (product + ".jsonl")
        path.parent.mkdir(parents=True,exist_ok=True)
        counts = Counter()
        with path.open("w",encoding="utf-8",newline="\n") as out:
            for locator,row in read_product(root,product):
                pairs = sorted(row.items())
                counts[checksum(pairs)] += 1
                out.write(canonical([locator,pairs])+"\n")
        if not counts:
            raise ValueError(f"Empty catalogue product {product}")
        hash_value = checksum(sorted(counts.items()))
        self.edition = key("se1",product,"public-fields-2",hash_value)
        self.w.add("source_edition",source_edition_id=self.edition,source_product_id=product,
                   projection_version="public-fields-2",publisher=PUBLISHERS[prefix],content_sha256=hash_value,
                   source_format="maintained_csv" if prefix=="maintained" else "csv")
        self.coverage.append(dict(product=product,country=country,rows=sum(counts.values()),sha256=hash_value,
                                  projection_version="public-fields-2",state="included"))
        import json
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                locator,pairs = json.loads(line)
                self.locator = f"row:{locator}"
                self.consume(dict(pairs), id_field, ns, kind, prefix)
        self.w.flush()
        repeats = [(n,o) for o,n in self.observations.items() if n>1]
        if repeats:
            import pyarrow as pa
            batch = pa.table({"n":[v[0] for v in repeats],"o":[v[1] for v in repeats]})
            self.w.db.register("repeat_counts",batch)
            self.w.db.execute("update source_observation set occurrence_count=n from repeat_counts where source_observation_id=o")
            self.w.db.unregister("repeat_counts")

    def consume(self, row, id_field, ns, kind, prefix):
        rid = self.record(ns,row[id_field])
        provider = {k:v for k,v in row.items() if k in PROVIDER_FIELDS}
        owner = {k:v for k,v in row.items() if k not in PROVIDER_FIELDS}
        if prefix == "rqia" and "provider_name" in row:
            owner["provider_field"] = row["provider_name"]
        if "address_4" in row and not owner.get("town"):
            owner["town"] = row["address_4"]
        oid = self.observe(rid,ns,owner,id_field,kind)
        for field,code,meaning in (("operator","RE6","operator_of_source_record"),
                                   ("commissioner","RE4","commissioner_of_source_record"),
                                   ("trust_code",None,"operator_of_source_record")):
            if text(row.get(field)):
                self.relationship(rid,oid,self.record("ods",row[field]),field,code,meaning)
        area = text(row.get("health_board_code")) or text(row.get("health_board_name"))
        if area:
            field = "health_board_code" if text(row.get("health_board_code")) else "health_board_name"
            target = self.record("area_scotland_"+field,area)
            self.relationship(rid,oid,target,field,None,"geography_of_source_record")
        if prefix in PROVIDERS:
            field,pns = PROVIDERS[prefix]
            if not text(provider.get(field)):
                return
            target = self.record(pns,provider[field])
        elif prefix == "rqia" and normalise(provider.get("provider_name")) not in (None,"N A","UNKNOWN","NOT AVAILABLE"):
            field,pns="Provider","rqia_provider_endpoint"
            target=self.record(pns,provider["provider_name"],rid,field)
        else:
            return
        for k in ("address_1","address_2","town","postcode"):
            if "provider_"+k in provider:
                provider[k]=provider.pop("provider_"+k)
        target_obs=self.observe(target,pns,provider,field,"organisation","embedded_endpoint")
        self.relationship(rid,oid,target,field,None,"registered_provider_of_source_record",target_obs,
                          single=True,ended="deactivated" in self.product)
