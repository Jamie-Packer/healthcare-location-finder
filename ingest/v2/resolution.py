"""Resolve direct supported edges, then assign exact selectable groups."""

from collections import defaultdict
from itertools import combinations

from .identity import canonical, key, members, normalise
from .storage import Writer, rows

ORG_RULE = "org-conformance-1"
SITE_RULE = "site-preference-1"
GROUP_RULE = "location-grouping-1"


class Components:
    def __init__(self, records):
        self.parent = {r:r for r in records}

    def root(self, r):
        while self.parent[r] != r:
            self.parent[r] = self.parent[self.parent[r]]
            r = self.parent[r]
        return r

    def join(self,a,b):
        self.parent[self.root(a)] = self.root(b)

    def groups(self):
        result = defaultdict(list)
        for r in self.parent:
            result[self.root(r)].append(r)
        return result.values()


def decision(w, kind, left, right, group, outcome, reason, rule, evidence, component=None):
    if right and right < left:
        left,right = right,left
        swap = {"left":"right","right":"left","component":"component"}
        evidence = [(swap[s],r,t,i) for s,r,t,i in evidence]
    evidence = sorted(set(evidence))
    did = key("rd1",kind,left,right,group,rule,canonical(evidence))
    w.add("resolution_decision",resolution_decision_id=did,decision_kind=kind,left_record_id=left,
          right_record_id=right,location_group_id=group,decision_outcome=outcome,rule_version=rule,
          reason_code=reason,decision_group_key=component)
    for side,role,table,claim in evidence:
        w.add("resolution_evidence",resolution_evidence_id=key("re1",did,side,role,table,claim),
              resolution_decision_id=did,evidence_side=side,evidence_role=role,evidence_table=table,evidence_id=claim)


def prepare(db):
    db.execute("""create table profiles as
        select r.source_record_id rid,r.record_namespace ns,r.canonical_identifier code,
        o.source_observation_id oid,o.record_kind kind,e.source_product_id product,o.record_state state,
        o.native_class_code,o.native_class_label,o.service_category category,o.source_updated_date,
        n.source_name_id nid,n.name_text label,n.name_normalised norm,
        a.source_address_id aid,a.postcode_compact pc,a.postcode_status,a.ordinal,
        concat_ws(' ',a.address_line_1,a.address_line_2,a.address_line_3,a.town) street,
        case when e.source_product_id='ods/ephpsite' then 3 when r.record_namespace='cqc_location' then 2
             when r.record_namespace='ods' then 0 else 1 end pref
        from source_observation o join source_record r using(source_record_id)
        join source_edition e using(source_edition_id)
        left join source_name n on n.source_observation_id=o.source_observation_id and n.name_kind='primary'
        left join source_address a on a.source_observation_id=o.source_observation_id
        """)
    db.execute("""create table selected as select * from profiles
        where state='active' and kind in ('site','service','practice','service_base')
        and coalesce(native_class_code,'') not like '%RO31%' and product <> 'ord/organisation'
        qualify row_number() over(partition by rid order by pref,source_updated_date desc nulls last,
            (norm is not null and pc is not null) desc,code,product,norm,pc,street,ordinal,label,nid,aid,oid)=1""")


def organisations(db,w,enable_address):
    sql = """select r.source_record_id rid,r.record_namespace ns,r.canonical_identifier code,
            p.nid,p.label,p.norm,p.product,p.state,p.native_class_label,r.identity_basis
            from source_record r left join profiles p on p.rid=r.source_record_id and p.kind='organisation'
            where p.kind='organisation' or (r.source_record_id in
            (select target_record_id from source_relationship where interpretation_kind<>'geography_of_source_record'))
            qualify row_number() over(partition by r.source_record_id order by
            case when p.state='active' then 0 else 1 end, p.nid is null,p.product,p.label,p.nid)=1"""
    org = {r["rid"]:r for r in rows(db,sql)}
    legal = defaultdict(set)
    evidence = defaultdict(list)
    for r in rows(db,"""select distinct o.source_record_id rid,i.identifier_canonical code,i.source_identifier_id claim
          from source_identifier i join source_observation o using(source_observation_id)
          where o.record_state='active' and i.identifier_system='uk_companies_house'
          and i.identifier_canonical is not null"""):
        legal[r["rid"]].add(r["code"])
        evidence[r["code"]].append((r["rid"],r["claim"]))
    def grain(r):
        if r["product"] in ("ods/etr","ods/wlhb","ods/niorg"):
            return "public_nhs"
        if legal[r["rid"]]:
            return "legal_provider"
        if r["product"] == "ods/ephp":
            return "operational_provider"
        return "unknown"
    graph=Components(org)
    edges=[[],[]]
    def propose(level,a,b,reason,claims):
        if a != b:
            edges[level].append((a,b,reason,claims))
    for bucket in evidence.values():
        by_owner=defaultdict(list)
        for r,c in bucket:
            by_owner[r].append(c)
        for a,b in combinations(sorted(by_owner),2):
            propose(0,a,b,"qualified_identifier",[(s,"identity_claim","source_identifier",c)
                    for s,r in (("left",a),("right",b)) for c in by_owner[r]])
    publics={r["code"]:r for r in org.values() if grain(r)=="public_nhs" and r["state"]=="active"}
    for r in org.values():
        p=publics.get(r["code"])
        if p and r["ns"]=="cqc_provider" and r["state"]=="active" and r["norm"] and r["norm"]==p["norm"]:
            propose(0,r["rid"],p["rid"],"explicit_cross_reference",[
                ("left","chosen_name","source_name",r["nid"]),("right","chosen_name","source_name",p["nid"])])
    if enable_address:
        pairs=defaultdict(dict)
        for r in rows(db,"""select p.*,a.address_role,a.address_line_1,a.address_line_2,a.address_line_3,a.town
                  from profiles p join source_address a on p.aid=a.source_address_id
                  where kind='organisation' and state='active' and norm is not null and pc is not null
                  and a.address_line_1 is not null and a.town is not null
                  and a.address_role in ('provider_registered','provider_contact') order by rid,nid,aid"""):
            role=grain(org[r["rid"]])
            if role=="unknown":
                continue
            token=tuple([role,r["norm"],r["pc"],r["address_role"]]+[normalise(r[k]) for k in
                        ("address_line_1","address_line_2","address_line_3","town")])
            pairs[token].setdefault(r["rid"],r)
        for match in pairs.values():
            for a,b in combinations(match,2):
                propose(1,a,b,"exact_name_address",[(s,role,t,match[e][k]) for s,e in (("left",a),("right",b))
                       for role,t,k in (("chosen_name","source_name","nid"),("chosen_address","source_address","aid"))])
    basis={}
    seen=set()
    for level in edges:
        proposed=Components(org)
        for r in org:
            proposed.join(r,graph.root(r))
        for a,b,_,_ in level:
            proposed.join(a,b)
        conflicts={}
        for group in proposed.groups():
            companies=set().union(*(legal[r] for r in group))
            public={org[r]["code"] for r in group if grain(org[r])=="public_nhs"}
            grains={grain(org[r]) for r in group} - {"unknown"}
            conflicts[proposed.root(group[0])]=len(companies)>1 or len(public)>1 or len(grains)>1
        for a,b,reason,claims in level:
            marker=(min(a,b),max(a,b),reason,canonical(claims))
            if marker in seen:
                continue
            seen.add(marker)
            veto=conflicts[proposed.root(a)]
            decision(w,"organisation_identity_link",a,b,None,"withheld" if veto else "accepted",
                     "component_conflict" if veto else reason,ORG_RULE,claims)
            if not veto:
                graph.join(a,b)
                for r in (a,b):
                    basis[r]=("verified_cross_reference" if reason=="explicit_cross_reference" else reason,claims[0][3])
    ranks=["ods","cqc_provider","ciw_provider","care_inspectorate_provider","phs_health_board"]
    mapping={}
    for group in graph.groups():
        def rank(r):
            ns=org[r]["ns"]
            return (ranks.index(ns) if ns in ranks else 8,org[r]["code"] or "",r)
        anchor=min(group,key=rank)
        kind=next((grain(org[r]) for r in sorted(group,key=rank) if grain(org[r])!="unknown"),"unknown")
        named=[r for r in group if org[r]["nid"]]
        def display_rank(r):
            source=org[r]
            preferred=source["ns"]=="ods" if kind in ("public_nhs","statutory_other") else source["ns"] in ranks[1:4]
            return (source["state"]!="active",not preferred,rank(r))
        best=org[min(named,key=display_rank)] if named else org[anchor]
        oid=key("org1","organisation-source-anchor-1",anchor)
        derived=org[anchor]["identity_basis"]=="derived_endpoint"
        w.add("organisation",organisation_id=oid,organisation_name=best["label"] or f"{best['ns']}: {best['code']}",
              name_basis="source_name" if named else "identifier_fallback",preferred_source_name_id=best["nid"],
              anchor_record_id=anchor,organisation_kind=kind,identity_status="conformed" if len(group)>1 else
              "unresolved_endpoint" if derived or not named else "source_specific",
              organisation_name_group_key=key("ong1","name-norm-1",best["norm"]) if best["norm"] else None,
              conformance_method_version=ORG_RULE,member_set_fingerprint=members(group),
              member_set_fingerprint_scheme="source-record-set-1")
        for r in group:
            b,e=basis.get(r,("derived_endpoint" if derived else "native_identity",None))
            mapping[r]=oid
            w.add("organisation_record",organisation_record_id=key("or1",oid,r),organisation_id=oid,
                  source_record_id=r,mapping_basis=b,evidence_key=e,method_version=ORG_RULE)
    return mapping


def locations(db,w,orgs):
    sites={r["rid"]:r for r in rows(db,"select * from selected")}
    graph=Components(sites)
    ods={r["code"]:r for r in sites.values() if r["product"] in ("ods/ets","ods/ephpsite","ods/wlhbsite")}
    parents=defaultdict(set)
    for r in rows(db,"""select distinct subject_record_id rid,target_record_id target
                       from source_relationship join selected on subject_observation_id=oid
                       where interpretation_kind in ('operator_of_source_record','registered_provider_of_source_record')"""):
        if r["target"] in orgs:
            parents[r["rid"]].add(orgs[r["target"]])
    candidates=defaultdict(list)
    for r in rows(db,"""select s.rid,s.code,i.identifier_value,i.source_identifier_id claim,
        i.identifier_role from selected s join source_identifier i on i.source_observation_id=s.oid
        where s.ns='cqc_location' and i.identifier_role in ('native_id','same_record_cross_reference')
        qualify dense_rank() over(partition by s.rid order by (identifier_role='same_record_cross_reference') desc)=1"""):
        target=ods.get(r["identifier_value"].upper().strip())
        if target:
            candidates[target["rid"]].append(r)
    site_basis={}
    for a,links in candidates.items():
        explicit=[r for r in links if r["identifier_role"]=="same_record_cross_reference"]
        for link in links:
            b=link["rid"]
            direct=link in explicit
            ambiguous=len(explicit)>1 if direct else len(links)>1
            accepted=not ambiguous and (direct or bool(parents[a] & parents[b]))
            reason=("explicit_cross_reference" if direct else "legacy_validated_cross_reference") if accepted else (
                "ambiguous_target" if ambiguous else "insufficient_evidence")
            decision(w,"location_identity_link",a,b,None,"accepted" if accepted else "ambiguous" if ambiguous else "withheld",
                     reason,SITE_RULE,[("left","component_member","source_record",a),
                                       ("right","identity_claim","source_identifier",link["claim"])])
            if accepted:
                graph.join(a,b)
                site_basis[b]="source_cross_reference" if direct else reason
    groups=defaultdict(list)
    for unit in graph.groups():
        anchor=min(unit,key=lambda r:(sites[r]["ns"]!="ods",sites[r]["ns"] not in ("phs_hospital","phs_practice"),
                                     sites[r]["code"],r))
        def preference(r):
            v=sites[r]
            return (not bool(v["norm"] and v["pc"]),v["pref"],v["code"],v["product"],v["norm"] or "",
                    v["pc"] or "",v["street"],v["ordinal"] or 0,v["oid"])
        representative=min(unit,key=preference)
        s=sites[representative]
        complete=bool(s["norm"] and s["pc"])
        gid=(key("lg1","location-name-postcode-1",s["norm"],s["pc"]) if complete else
             key("lg1","location-source-fallback-1",anchor))
        groups[gid].append((preference(representative),anchor,unit,s,complete))
    for gid,units in groups.items():
        _,anchor,_,rep,complete=min(units,key=lambda u:(u[0],u[1]))
        records=[r for _,_,unit,_,_ in units for r in unit]
        pc=rep["pc"] if complete else None
        reason=None
        if not complete:
            reason="missing_name" if not rep["norm"] else "invalid_postcode" if rep["postcode_status"]=="invalid" else "missing_postcode"
        w.add("location_group",location_group_id=gid,display_name=rep["label"] or f"{rep['ns']}: {rep['code']}",
              grouping_name_normalised=rep["norm"] if complete else None,grouping_postcode_compact=pc,
              display_postcode=pc[:-3]+" "+pc[-3:] if pc else None,grouping_source_name_id=rep["nid"] if complete else None,
              grouping_source_address_id=rep["aid"] if complete else None,group_kind="suggested_exact_group" if len(units)>1 else
              "source_linked_unit" if len(records)>1 else "source_singleton",resolution_status="suggested",fallback_reason=reason,
              grouping_key_scheme="location-name-postcode-1" if complete else "location-source-fallback-1",
              grouping_method_version=GROUP_RULE,source_preference_version=SITE_RULE,member_record_count=len(records),
              member_set_fingerprint=members(records),member_set_fingerprint_scheme="source-record-set-1")
        for _,anchor,unit,s,complete in units:
            nid=s["nid"] if complete else None
            aid=s["aid"] if complete else None
            evidence=[("component","chosen_name","source_name",nid),("component","chosen_address","source_address",aid)] if complete else [
                      ("left","component_member","source_record",anchor)]
            decision(w,"location_group_assignment",anchor,None,gid,"accepted","exact_name_postcode" if complete else
                     "unusable_grouping_key",GROUP_RULE,evidence)
            for r in unit:
                w.add("location_record",location_record_id=key("lr1",gid,r,"selection_member"),location_group_id=gid,
                      source_record_id=r,selected_observation_id=sites[r]["oid"],unit_anchor_record_id=anchor,
                      unit_source_name_id=nid,unit_source_address_id=aid,mapping_kind="selection_member",
                      mapping_basis=site_basis.get(r,"exact_name_postcode" if len(units)>1 else "source_singleton"),
                      method_version=GROUP_RULE)


def resolve(db, enable_address=False):
    prepare(db)
    writer=Writer(db)
    mapping=organisations(db,writer,enable_address)
    locations(db,writer,mapping)
    writer.flush()
