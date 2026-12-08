"""Retain native observations and relationship claims before identity resolution."""

from collections import Counter
import csv
from shutil import copyfile
from ingest.geography import POSTCODE_POLICY

from .identity import calendar, canonical, checksum, identifier, key, normalise, postcode
from .products import PROVIDER_FIELDS, PROJECTION_VERSION, SEEDS, properties, read_projection, project_file, source_field

PUBLISHERS = dict(ods="NHS England", cqc="Care Quality Commission", ciw="Care Inspectorate Wales",
                  care_inspectorate="Care Inspectorate", phs="Public Health Scotland", rqia="RQIA",
                  maintained="Maintained Northern Ireland hospital list")
PROVIDERS = {"cqc": ("provider_id","cqc_provider"), "ciw": ("provider_urn","ciw_provider"),
             "care_inspectorate": ("provider_id","care_inspectorate_provider")}
ATTRIBUTES = set("role allocation_subtype prescribing_setting_roles record_class service_subtype primary_category care_home sector category practice_type combined_service combined_case checked_on council_name local_authority local_authority_name region_name provider_type provider_ownership health_board_name council_code high_level_geography max_approved_places domiciliary_area".split())
ADDRESSES = ("address_1","address_2","address_3","town","postcode","country_name","uprn","address_text")
ADDRESS_COLS = ("address_line_1","address_line_2","address_line_3","town","postcode","country_name","uprn","address_text")
RULE = "register-interpretation-1"
DATE_FIELDS = {
    "legal_start":"legal_start_date", "legal_end":"legal_end_date",
    "operational_start":"operational_start_date", "operational_end":"operational_end_date",
    "registered_on":"registration_start_date", "valid_from":"registration_start_date",
    "valid_to":"registration_end_date", "provider_registered_on":"registration_start_date",
    "updated":"source_updated_date",
}
PROVIDER_PLACEHOLDERS = {"N A","NA","UNKNOWN","NOT AVAILABLE","NOT RECORDED","NOT APPLICABLE"}


ODS_RELATIONS = (("operator", "RE6", "operator_of_source_record"),
                 ("commissioner", "RE4", "commissioner_of_source_record"),
                 ("trust_code", None, "operator_of_source_record"))


def observation_state(product, row, origin, evaluation, owner_state=None):
    prefix = product.split("/")[0]
    status = text(row.get("status")) or text(row.get("dormant"))
    native = (status or "").strip().upper()
    if origin == "embedded_endpoint" and (
            product == "cqc/deactivated_locations" or (owner_state is not None and owner_state != "active")):
        return "unknown", "not_supplied", None
    if product == "cqc/deactivated_locations":
        return "inactive", "product_scope", None
    if native in ("CLOSED", "INACTIVE", "CANCELLED", "DEACTIVATED", "ARCHIVED") or row.get("dormant") == "Y":
        return "inactive", "explicit", None

    timing = ()
    if prefix in ("ods", "ord"):
        timing = ("legal_start", "legal_end")
        if prefix == "ord" and (text(row.get("operational_start")) or text(row.get("operational_end"))):
            timing = ("operational_start", "operational_end")
    elif origin == "independent_record":
        timing = {"cqc": ("valid_from", "valid_to"),
                  "care_inspectorate": ("registered_on", None)}.get(prefix, ())
    if timing:
        start_field, end_field = timing
        start, end = (calendar(row.get(field)) for field in timing)
        if any(text(row.get(field)) and calendar(row[field]) is None for field in timing):
            return "unknown", "explicit", ("unparseable_applicable_date", timing)
        if start and end and start > end:
            return "unknown", "explicit", ("reversed_applicable_interval", timing)
        if end and end <= evaluation:
            if native == "ACTIVE":
                return "unknown", "explicit", ("status_date_conflict", timing)
            return "inactive", "explicit", None
        if start and start > evaluation:
            return "unknown", "explicit", ("not_yet_effective", timing)
    if prefix == "ord" and native != "ACTIVE":
        return "unknown", "explicit" if status else "not_supplied", None
    if prefix == "ods" and native and native != "ACTIVE":
        return "unknown", "explicit", None
    return "active", "explicit" if status else "product_scope", None


def native(namespace, value):
    return key("sr1", namespace, identifier(namespace,value))


def text(value):
    return value if value and value.strip() else None


def category(product, kind, row, mapping):
    if kind not in ("site","practice","service","service_base"):
        return None
    if kind == "practice":
        return "gp"
    label = next((row[k].strip() for k in ("service_type", "category", "primary_category") if text(row.get(k))), "")
    if row.get("care_home") == "Y":
        return "care_home"
    if product == "rqia/services" and label == "Independent Hospital (IH)":
        # Preserve the register's broad-category convention for this native class.
        return "hospital" if "HOSPITAL" in (normalise(row.get("name")) or "") else "other"
    mapped = mapping.get((product.split("/")[0],label))
    if mapped:
        return mapped
    if label.lower().startswith("gp") or "general practice" in label.lower():
        return "gp"
    if "community based adult social care" in label.lower():
        return "home_care"
    if product in ("phs/hospitals", "maintained/ni_hsc_hospitals") or "HOSPITAL" in (
            normalise(label or row.get("name")) or ""):
        return "hospital"
    return "other"


class Facts:
    def __init__(self, writer, evaluation):
        self.w = writer
        self.evaluation = evaluation
        self.records = set()
        self.coverage = []
        self.seen_assertions = set()
        self.observations = Counter()
        self.embedded_unknown = set()
        self.last_state = None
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

    def observe(self, rid, ns, row, id_field, kind, origin="independent_record", slots=(), retained_attributes=(),
                interval_issue=None, owner_state=None):
        primary = "provider_name" if origin == "embedded_endpoint" else "name"
        scalar = {target:calendar(row[k]) for k,target in DATE_FIELDS.items() if text(row.get(k))}
        label = next((row[k] for k in ("service_type","category","primary_category","provider_type") if text(row.get(k))), None)
        status = text(row.get("status")) or text(row.get("dormant"))
        state, scope, issue = observation_state(self.product, row, origin, self.evaluation, owner_state=owner_state)
        mapped = category(self.product, kind, row, self.categories)
        if mapped == "home_care" and kind == "service":
            kind = "service_base"
        def field(k):
            if origin == "embedded_endpoint" and k in ("address_1", "address_2", "address_3", "town", "postcode"):
                return source_field(self.product, "provider_" + k)
            if self.product.startswith("ord/"):
                if k in ("legal_start","legal_end","operational_start","operational_end"):
                    family, edge = k.split("_")
                    return f"Date.{family.title()}.{edge.title()}"
                return {"code":"OrgId.extension","name":"Name","updated":"LastChangeDate",
                        "record_class":"orgRecordClass","role":"Roles.Role.id"}.get(k,k)
            return source_field(self.product,k)
        preferred = primary
        names = [(field(k),"primary" if k==preferred else role,0,row[k]) for k,role in (
            (primary,"alternative"),("alternative","alternative"),("brand_name","brand"),("known_as","known_as")
        ) if text(row.get(k))]
        ids = [(field(k),issuer,row[k],role) for k,issuer,role in [
            (id_field,ns,"native_id"),("ods_code","ods","same_record_cross_reference"),
            ("company_number","uk_companies_house","legal_registration"),
            ("charity_number",ns+"_charity_unspecified","other")] if text(row.get(k))]
        addr = {k:text(row.get(k)) for k in ADDRESSES}
        if self.product in ("phs/hospitals", "phs/gp_practices") and not addr["town"]:
            # AddressLine4 supplies the fourth component of this composite
            # address. It is not a native Town field or a supplied Town blank.
            addr["town"] = text(row.get("address_4"))
        role = "provider_contact" if kind == "organisation" else "service_base" if kind == "service_base" else "service_location"
        if self.product.startswith("ord/"):
            address_field = "GeoLoc.Location"
        elif kind=="organisation" and origin=="embedded_endpoint":
            address_field = field("provider_address_1")
        else:
            address_field = field("address_1")
        address_claims = [(address_field,role,0,*addr.values())] if any(addr.values()) else []
        for ordinal, secondary in enumerate((row.get("other_service_postcodes") or "").splitlines()):
            if not text(secondary):
                continue
            address_claims.append((field("other_service_postcodes"),"other_service_location",ordinal,
                                   None,None,None,None,secondary,None,None,None))
        retained = ATTRIBUTES | DATE_FIELDS.keys() | {"operator_legal_start","operator_legal_end","health_board_code"}
        attrs = [(field(k),k,0,"datetime" if k in DATE_FIELDS and text(row[k]) and len(row[k])>10 else
                  "date" if k in DATE_FIELDS or k in ("operator_legal_start","operator_legal_end","checked_on") else
                  "integer" if k=="max_approved_places" else "text",row[k])
                 for k in row if k in retained]
        blank_fields = {*ADDRESSES,"address_4",primary,"alternative","brand_name","known_as","company_number","charity_number"}
        attrs.extend((field(k),k+"_blank",0,"text",row[k]) for k in row if k in blank_fields and not text(row[k]))
        # Keep existing slot ordinals after removing the redundant raw copies.
        attrs.extend((field(k),"provider_field",int(k in retained or k in ("operator","commissioner")),"reference",value)
                     for k,value in slots)
        attrs.extend(retained_attributes)
        for ordinal, native_role in enumerate(row.get("native_roles",())):
            attrs.append(("Roles.Role","native_role",ordinal,"reference",canonical(native_role)))
        # ORD's typed representative can change as time advances. Its exact
        # observation identity binds to the original interval list instead.
        exact_dates = DATE_FIELDS if not self.product.startswith("ord/") else ("updated",)
        exact_fields = ("record_class","role","service_type","category","primary_category","status","dormant",*exact_dates)
        exact_attrs = [a for a in attrs if a[1] not in DATE_FIELDS or a[1] in exact_dates]
        content = [ns, identifier(ns,row[id_field]) if text(row.get(id_field)) else None,
                   [row.get(k) for k in exact_fields], sorted(names,key=canonical), sorted(ids,key=canonical),
                   sorted(address_claims,key=canonical), sorted(exact_attrs,key=canonical)]
        oid = key("so1",rid,self.edition,checksum(content))
        if interval_issue == "invalid_applicable_interval" and state == "active":
            state, scope = "unknown", "explicit"
        self.last_state = state
        if oid in self.observations:
            self.observations[oid] += 1
            if oid in self.embedded_unknown and state == "active":
                self.embedded_unknown.remove(oid)
                for buffered in self.w.buffers["source_observation"]:
                    if buffered["source_observation_id"] == oid:
                        buffered["record_state"] = state
                        buffered["state_basis"] = scope
                        break
                else:
                    self.w.db.execute(
                        "update source_observation set record_state=?, state_basis=? where source_observation_id=?",
                        [state, scope, oid],
                    )
            return oid
        self.observations[oid] = 1
        if origin == "embedded_endpoint" and state != "active" and self.product != "cqc/deactivated_locations":
            self.embedded_unknown.add(oid)
        if issue:
            reason, fields = issue
            path = field(next(k for k in fields if text(row.get(k))))
            attrs.append((path,"observation_date_issue",1,"text",reason))
        if interval_issue:
            attrs.append(("Date", "observation_date_issue", 1, "text", interval_issue))
        self.w.add("source_observation", source_observation_id=oid, source_record_id=rid,
                   source_edition_id=self.edition,observation_origin=origin,source_locator=self.locator,
                   occurrence_count=1,record_kind=kind,native_class_code=text(row.get("role")) or text(row.get("record_class")),
                   native_class_label=label,native_status=status,record_state=state,state_basis=scope,
                   service_category=mapped,service_category_rule="service-category-1" if mapped else None, **scalar)
        for k,typ,ordinal,value in names:
            self.w.add("source_name",source_name_id=key("sn1",oid,k,str(ordinal),value),source_observation_id=oid,
                       source_field=k,name_kind=typ,ordinal=ordinal,name_text=value,name_normalised=normalise(value),
                       normalisation_version="name-norm-1")
        for k,issuer,value,typ in ids:
            self.w.add("source_identifier",source_identifier_id=key("si1",oid,k,issuer,value,typ),
                       source_observation_id=oid,source_field=k,identifier_system=issuer,identifier_value=value,
                       identifier_canonical=identifier(issuer,value),identifier_role=typ,claim_basis="source_asserted")
        for path,kind,ordinal,*values in address_claims:
            address = dict(zip(ADDRESS_COLS,values))
            compact = postcode(address["postcode"])
            pc_state = "usable_shape" if compact else "invalid" if address["postcode"] else "missing"
            self.w.add("source_address",source_address_id=key("sa1",oid,kind,path,str(ordinal)),
                       source_observation_id=oid,source_field=path,address_role=kind,ordinal=ordinal,
                       **address,postcode_compact=compact,postcode_status=pc_state,
                       postcode_lookup_outcome="not_attempted" if compact else pc_state,
                       postcode_lookup_rule=POSTCODE_POLICY if compact and compact.startswith('BT') else "nspl-1")
        for path,name,ordinal,typ,value in attrs:
            self.w.add("source_attribute",source_attribute_id=key("st1",oid,path,str(ordinal)),
                       source_observation_id=oid,source_field=path,attribute_key=name,ordinal=ordinal,value_type=typ,
                       value_text=text(value),value_presence="value" if text(value) else "supplied_blank")
        return oid

    def relationship(self, rid, oid, target, field, code, meaning, target_obs=None, single=False, ended=False, dates=None):
        dates = dates or {}
        path = source_field(self.product,field)
        bucket = key("ac1","endpoint-field-bucket-1",self.product,rid,target,code,path)
        retained = canonical([code,path,sorted(dates.items()),"inactive" if ended else None])
        aid = key("as1",self.edition,rid,target,field,oid,target_obs,checksum(retained))
        if aid in self.seen_assertions:
            return
        self.seen_assertions.add(aid)
        parsed = {field:calendar(value) for field,value in dates.items()}
        start, end = parsed.get("legal_start_date"), parsed.get("legal_end_date")
        if any(text(value) and parsed[field] is None for field, value in dates.items()) or (start and end and start > end):
            # The date texts are already retained as native claim attributes on the observation.
            self.w.add("source_attribute", source_attribute_id=key("st1",oid,path,"2"),
                       source_observation_id=oid,source_field=path,attribute_key="relationship_date_issue",
                       ordinal=2,value_type="text",value_text="invalid_applicable_interval",value_presence="value")
        self.w.add("source_relationship",assertion_id=aid,source_edition_id=self.edition,subject_record_id=rid,
                   target_record_id=target,subject_observation_id=oid,target_observation_id=target_obs,
                   assertion_comparison_key=bucket,assertion_comparison_scheme="endpoint-field-bucket-1",
                   source_field_key=key("fs1",self.product,rid,path) if single else None,
                   source_field=path,native_relation_code=code,assertion_state="inactive" if ended else "active",
                   native_relation_label={"RE4":"IS COMMISSIONED BY","RE6":"IS OPERATED BY"}.get(code),
                   state_basis="product_scope",source_locator=self.locator,interpretation_kind=meaning,
                   interpretation_rule=RULE,**parsed)

    def product_rows(self, root, product, cache, source=None, metadata=None):
        self.product = product
        self.observations.clear()
        self.embedded_unknown.clear()
        self.seen_assertions.clear()
        id_field, ns, kind, country = properties(product)
        prefix = product.split("/")[0]
        # Physical locators are provenance. Compared editions use the
        # canonical multiset of projected native facts.
        path = cache / (product + ".jsonl")
        path.parent.mkdir(parents=True,exist_ok=True)
        if source:
            copyfile(source, path)
        else:
            project_file(root, product, path)
        metadata = metadata or {}
        counts = Counter()
        for _, row in read_projection(path, product):
            counts[checksum(sorted(row.items()))] += 1
        if not counts:
            raise ValueError(f"Empty catalogue product {product}")
        hash_value = checksum(sorted(counts.items()))
        self.edition = key("se1",product,PROJECTION_VERSION,hash_value)
        self.w.add("source_edition",source_edition_id=self.edition,source_product_id=product,
                   projection_version=PROJECTION_VERSION,publisher=PUBLISHERS[prefix],content_sha256=hash_value,
                   source_format="maintained_csv" if prefix=="maintained" else "ods" if prefix=="cqc" else
                   "xlsx" if prefix=="rqia" else "csv",
                   source_url=metadata.get("source_url"), licence_url=metadata.get("licence_url"),
                   published_date=calendar(metadata.get("published_date")))
        self.coverage.append({**metadata, "product":product,"country":country,"rows":sum(counts.values()),
                              "sha256":hash_value,"projection_version":PROJECTION_VERSION,
                              "state":metadata.get("state","included")})
        for locator, row in read_projection(path, product):
            self.locator = f"row:{locator}"
            self.consume(row, id_field, ns, kind, prefix)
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
        provider_field = "provider_name" if prefix=="rqia" else PROVIDERS.get(prefix,(None,None))[0]
        slots = [(field,row[field]) for field in (provider_field, *(f for f,_,_ in ODS_RELATIONS)) if field in row]
        oid = self.observe(rid,ns,owner,id_field,kind,slots=slots)
        owner_state = self.last_state
        for field,code,meaning in ODS_RELATIONS:
            if text(row.get(field)):
                dates = ({f"legal_{edge}_date":row.get(f"operator_legal_{edge}") for edge in ("start","end")}
                         if field=="operator" and self.product=="ods/epraccur" else None)
                self.relationship(rid,oid,self.record("ods",row[field]),field,code,meaning,single=True,dates=dates)
        area = text(row.get("health_board_code")) or text(row.get("health_board_name"))
        if area:
            field = "health_board_code" if text(row.get("health_board_code")) else "health_board_name"
            target = self.record("area_scotland_"+field,area)
            self.relationship(rid,oid,target,field,None,"geography_of_source_record")
        if area := text(row.get("high_level_geography")):
            self.relationship(rid,oid,self.record("area_ni_lcg",area),"high_level_geography",None,"geography_of_source_record")
        if prefix in PROVIDERS:
            field,pns = PROVIDERS[prefix]
            if not text(provider.get(field)):
                return
            target = self.record(pns,provider[field])
        elif prefix == "rqia" and normalise(provider.get("provider_name")) not in {None,*PROVIDER_PLACEHOLDERS}:
            field,pns="provider_name","rqia_provider_endpoint"
            target=self.record(pns,provider[field],rid,source_field(self.product,field))
        else:
            return
        for k in ("address_1","address_2","address_3","town","postcode"):
            if "provider_"+k in provider:
                provider[k]=provider.pop("provider_"+k)
        target_obs=self.observe(target,pns,provider,None if prefix=="rqia" else field,"organisation",
                                "embedded_endpoint",owner_state=owner_state)
        self.relationship(rid,oid,target,field,None,"registered_provider_of_source_record",target_obs,
                          single=True,ended="deactivated" in self.product)
