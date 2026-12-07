"""Resolve direct supported edges, then assign exact selectable groups."""

from collections import defaultdict
import csv
from itertools import combinations
from pathlib import Path

from .identity import canonical, key, members, normalise
from .relational import selection_stages
from .storage import Writer, rows

ORG_RULE = "org-conformance-3"
SITE_RULE = "site-preference-3"
GROUP_RULE = "location-grouping-1"
CONFLICT_RULE = "qualified-identifier-conflicts-2"
LEGACY_NHS_RULE = "cqc-ods-public-provider-2"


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


def organisations(db,w,enable_address):
    org = {r["rid"]:r for r in rows(db,"select * from organisation_profiles")}
    legal = defaultdict(lambda:defaultdict(set))
    evidence = defaultdict(list)
    # Reviewed exclusions qualify a particular native claim, not name equality.
    with Path(__file__).with_name('company_identity_exclusions.csv').open(encoding='utf-8', newline='') as stream:
        exclusions = {(r['record_namespace'], r['native_identifier'], normalise(r['observed_name']),
                       r['company_number']) for r in csv.DictReader(stream)}
    blocked = set()
    for r in rows(db,"""select distinct o.rid,i.identifier_canonical code,i.source_identifier_id claim
          ,o.ns,o.label,o.code native_code
          from source_identifier i join organisation_observations o on o.oid=i.source_observation_id
          where o.state='active' and i.identifier_system='uk_companies_house'
          and i.identifier_canonical is not null"""):
        legal[r["rid"]][r["code"]].add(r["claim"])
        evidence[r["code"]].append((r["rid"],r["claim"]))
        if (r['ns'], r['native_code'], normalise(r['label']), r['code']) in exclusions:
            blocked.add((r['rid'], r['code']))
    crosswalk_grain = set()
    observed_grains = defaultdict(set)
    grain_observations = defaultdict(set)
    incompatible_public_ownership = set()

    def declared_grain(r):
        role = normalise(r["provider_ownership"] or r["native_class_label"])
        if r["product"] in ("ods/etr", "ods/wlhb", "ods/niorg") or role in ("NHS BODY", "LOCAL HEALTH BOARD"):
            return "public_nhs"
        if role == "LOCAL AUTHORITY":
            return "statutory_other"
        return "unknown"

    for r in rows(db,"""select distinct p.rid,p.oid,p.product,p.native_class_label,a.value_text provider_ownership
        from organisation_observations p left join source_attribute a on a.source_observation_id=p.oid
        and a.attribute_key='provider_ownership' where p.state='active'"""):
        value = declared_grain(r)
        if r["product"].startswith("cqc/") and r["provider_ownership"] and value != "public_nhs":
            incompatible_public_ownership.add(r["rid"])
            grain_observations[r["rid"]].add(r["oid"])
        if value != "unknown":
            observed_grains[r["rid"]].add(value)
            grain_observations[r["rid"]].add(r["oid"])

    def grain_evidence(rid, side):
        return [(side,"conflicting_claim","source_observation",oid) for oid in sorted(grain_observations[rid])]

    def grain(r, *, infer_from_registration=True):
        known = observed_grains[r["rid"]]
        if len(known) > 1:
            return "unknown"
        if r["rid"] in crosswalk_grain:
            return "public_nhs"
        if known:
            return next(iter(known))
        declared = declared_grain(r)
        if declared != "unknown":
            return declared
        if infer_from_registration and any((r['rid'], company) not in blocked for company in legal[r['rid']]):
            return "legal_provider"
        if r["product"] == "ods/ephp":
            return "operational_provider"
        return "unknown"
    graph=Components(org)
    edges=[[],[]]
    def propose(level,a,b,reason,claims):
        if a != b:
            if a > b:
                a,b=b,a
                claims=[({"left":"right","right":"left"}[s],role,table,claim) for s,role,table,claim in claims]
            edges[level].append((a,b,reason,claims))
    publics={r["code"]:r for r in org.values() if r["product"] in ("ods/etr","ods/wlhb","ods/niorg") and r["state"]=="active"}
    current_names={r["rid"]:r["names"] for r in rows(db,"""select rid,count(distinct norm) as names
          from organisation_observations where state='active' group by rid""")}
    native_claims={oid:claim for oid,claim in db.execute("""select source_observation_id,min(source_identifier_id)
        from source_identifier where identifier_role='native_id' group by 1""").fetchall()}
    for r in org.values():
        p=publics.get(r["code"])
        if p and r["ns"]=="cqc_provider" and r["state"]=="active":
            claims=[(s,"identity_claim","source_identifier",native_claims[q["oid"]])
                    for s,q in (("left",r),("right",p))]
            claims.extend((s,"chosen_name","source_name",q["nid"]) for s,q in (("left",r),("right",p)) if q["nid"])
            company_conflict = len(legal[r["rid"]].keys() | legal[p["rid"]].keys()) > 1
            claims.extend((s,"conflicting_claim" if company_conflict else "identity_claim","source_identifier",c)
                          for s,q in (("left",r),("right",p)) for ids in legal[q["rid"]].values() for c in ids)
            compatible = (r["rid"] not in incompatible_public_ownership and len(observed_grains[r["rid"]]) <= 1
                          and grain(r, infer_from_registration=False) in ("public_nhs","unknown"))
            if not compatible:
                claims.extend(grain_evidence(r["rid"], "left"))
            if (r["norm"] and r["norm"]==p["norm"] and current_names.get(r["rid"])==current_names.get(p["rid"])==1
                    and not company_conflict and compatible):
                crosswalk_grain.add(r["rid"])
                propose(0,r["rid"],p["rid"],"legacy_validated_cross_reference",claims)
            else:
                decision(w,"organisation_identity_link",r["rid"],p["rid"],None,"withheld",
                         "conflicting_identifier" if company_conflict else "incompatible_grain" if not compatible
                         else "insufficient_evidence",
                         LEGACY_NHS_RULE,claims)
    for company, bucket in evidence.items():
        by_owner=defaultdict(list)
        for r,c in bucket:
            by_owner[r].append(c)
        for a,b in combinations(sorted(by_owner),2):
            claims = [(s,"identity_claim","source_identifier",c)
                      for s,r in (("left",a),("right",b)) for c in by_owner[r]]
            ownership_conflict = (a, company) in blocked or (b, company) in blocked
            if ownership_conflict:
                claims.extend((s,'conflicting_claim','source_name',p['nid'])
                              for s,p in (('left',org[a]),('right',org[b])) if p['nid'])
                decision(w,'organisation_identity_link',a,b,None,'withheld','conflicting_identifier',CONFLICT_RULE,claims)
            elif grain(org[a]) == grain(org[b]) == "legal_provider":
                propose(0,a,b,"qualified_identifier",claims)
            else:
                claims.extend(grain_evidence(a, "left") + grain_evidence(b, "right"))
                decision(w,"organisation_identity_link",a,b,None,"withheld","incompatible_grain",CONFLICT_RULE,claims)
    if enable_address:
        pairs=defaultdict(dict)
        current_observations = defaultdict(set)
        current_addresses = defaultdict(set)
        pair_observations = defaultdict(set)
        for r in rows(db,"""select p.*,a.address_line_1,a.address_line_2,a.address_line_3,a.town
                  from organisation_observations p join organisation_profiles chosen using (rid,product)
                  left join source_address a on p.aid=a.source_address_id
                  where p.state='active' order by p.rid,p.nid,p.aid"""):
            rid = r["rid"]
            current_observations[rid].add(r["oid"])
            if r["aid"]:
                current_addresses[rid, r["oid"]].add(r["aid"])
            role=grain(org[r["rid"]])
            if role=="unknown" or not all(r[k] for k in ("norm", "pc", "address_line_1", "town")):
                continue
            street=[normalise(r[k]) for k in ("address_line_1","address_line_2","address_line_3")]
            town=normalise(r["town"])
            if not any(street) or not town:
                continue
            token=tuple([role,r["norm"],r["pc"],r["address_role"],*street,town])
            pairs[token].setdefault(rid,r)
            pair_observations[token, rid].add(r["oid"])
        for token, candidates in pairs.items():
            for a, b in combinations(candidates, 2):
                endpoints = (("left", a), ("right", b))
                claims = [(side, role, table, candidates[rid][field]) for side, rid in endpoints
                          for role, table, field in (("chosen_name", "source_name", "nid"),
                                                     ("chosen_address", "source_address", "aid"))]
                # Tied or undated observations must agree on the specific pair.
                unresolved = [(side, rid) for side, rid in endpoints
                              if pair_observations[token, rid] != current_observations[rid]]
                if unresolved:
                    for side, rid in unresolved:
                        for oid in current_observations[rid] - pair_observations[token, rid]:
                            claims.append((side, "conflicting_claim", "source_observation", oid))
                            claims.extend((side, "conflicting_claim", "source_address", aid)
                                          for aid in current_addresses[rid, oid])
                    decision(w, "organisation_identity_link", a, b, None, "ambiguous", "ambiguous_target", ORG_RULE, claims)
                else:
                    propose(1, a, b, "exact_name_address", claims)
    basis={}
    seen=set()
    verified=set()
    nhs_crosswalks=set()
    for level in edges:
        proposed=Components(org)
        for r in org:
            proposed.join(r,graph.root(r))
        for a,b,_,_ in level:
            proposed.join(a,b)
        components={}
        for group in proposed.groups():
            companies=set().union(*(legal[r].keys() for r in group))
            public={org[r]["code"] for r in group if org[r]["ns"]=="ods" and grain(org[r]) in ("public_nhs","statutory_other","operational_provider")}
            grains={grain(org[r]) for r in group} - {"unknown"}
            components[proposed.root(group[0])]=(group, len(companies)>1 or len(public)>1 or len(grains)>1
                                               or any((r,c) in blocked and any(c in legal[other] for other in group if other!=r)
                                                      for r in group for c in legal[r])
                                               or any(len(observed_grains[r])>1 for r in group))
        for a,b,reason,claims in sorted(level,key=canonical):
            marker=(min(a,b),max(a,b),reason,canonical(claims))
            if marker in seen:
                continue
            seen.add(marker)
            group,veto=components[proposed.root(a)]
            if veto:
                claims = [*claims,
                          *(("component","component_member","source_record",r) for r in group),
                          *(("component","conflicting_claim","source_identifier",c)
                            for r in group for ids in legal[r].values() for c in ids),
                          *(claim for r in group for claim in grain_evidence(r, "component"))]
            rule=(CONFLICT_RULE if veto else LEGACY_NHS_RULE if reason=="legacy_validated_cross_reference"
                  else ORG_RULE if reason=="exact_name_address" else CONFLICT_RULE)
            decision(w,"organisation_identity_link",a,b,None,"withheld" if veto else "accepted",
                     "component_conflict" if veto else reason,rule,claims,members(group))
            if not veto:
                graph.join(a,b)
                for r in (a,b):
                    basis.setdefault(r,("verified_cross_reference" if reason=="legacy_validated_cross_reference" else reason,
                                        claims[0][3]))
                if reason=="legacy_validated_cross_reference":
                    nhs_crosswalks.add((a,b))
                    cqc=org[a] if org[a]["ns"]=="cqc_provider" else org[b]
                    if cqc["oid"] not in verified:
                        verified.add(cqc["oid"])
                        w.add("source_identifier",source_identifier_id=key("si1",cqc["oid"],"Provider ID","ods",
                                  cqc["code"],"same_record_cross_reference"),source_observation_id=cqc["oid"],
                              source_field="Provider ID",identifier_system="ods",identifier_value=cqc["code"],
                              identifier_canonical=cqc["code"],identifier_role="same_record_cross_reference",
                              claim_basis="validated_source_rule",rule_version=LEGACY_NHS_RULE)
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
        w.add("organisation",organisation_id=oid,organisation_name=best["label"] if named else f"{best['ns']}: {best['code']}",
              name_basis="source_name" if named else "identifier_fallback",preferred_source_name_id=best["nid"] if named else None,
              anchor_record_id=anchor,organisation_kind=kind,identity_status="conformed" if len(group)>1 else
              "unresolved_endpoint" if derived or org[anchor]["oid"] is None else "source_specific",
              organisation_name_group_key=key("ong1","name-norm-1",best["norm"]) if named and best["norm"] else None,
              conformance_method_version=ORG_RULE,member_set_fingerprint=members(group),
              member_set_fingerprint_scheme="source-record-set-1")
        for r in group:
            b,e=basis.get(r,("derived_endpoint" if derived else "native_identity",None))
            mapping[r]=oid
            w.add("organisation_record",organisation_record_id=key("or1",oid,r),organisation_id=oid,
                  source_record_id=r,mapping_basis=b,evidence_key=e,method_version=ORG_RULE)
    return mapping, nhs_crosswalks


def locations(db,w,orgs,nhs_crosswalks):
    sites={r["rid"]:r for r in rows(db,"select * from selected")}
    graph=Components(sites)
    parents=defaultdict(set)
    parent_records=defaultdict(set)
    parent_claims=defaultdict(set)
    for r in rows(db,"""select distinct subject_record_id rid,target_record_id as target, assertion_id
                       from source_relationship join selected on subject_observation_id=oid
                       where interpretation_kind in ('operator_of_source_record','registered_provider_of_source_record')"""):
        if r["target"] in orgs:
            parents[r["rid"]].add(orgs[r["target"]])
            parent_records[r["rid"]].add(r["target"])
            parent_claims[r["rid"]].add(r["assertion_id"])
    candidates=defaultdict(list)
    for r in rows(db,"select * from site_identity_candidates order by target,rid,claim"):
        candidates[r["target"]].append(r)
    site_basis={}
    for a,links in candidates.items():
        explicit={r["rid"] for r in links if r["identifier_role"]=="same_record_cross_reference"}
        sources={r["rid"] for r in links}
        for link in links:
            b=link["rid"]
            direct=link["identifier_role"]=="same_record_cross_reference"
            ambiguous=((not direct and (link["observation_conflict"] or link["target_observation_conflict"])) or
                       link["target_conflict"] or link["source_conflict"] or
                       (len(explicit)>1 if direct else len(sources)>1))
            compatible=link["source_compatible"]
            shared_parent=len(parents[a])==1 and parents[a]==parents[b] and any(
                tuple(sorted((left,right))) in nhs_crosswalks for left in parent_records[a] for right in parent_records[b])
            same_premises = bool(sites[a]["pc"] and sites[a]["pc"] == sites[b]["pc"])
            accepted=compatible and not ambiguous and (direct or (shared_parent and same_premises))
            reason=("explicit_cross_reference" if direct else "legacy_validated_cross_reference") if accepted else (
                "ambiguous_target" if ambiguous else "incompatible_grain" if not compatible else "insufficient_evidence")
            evidence=[("left","identity_claim","source_identifier",link["target_claim"]),
                      ("right","identity_claim","source_identifier",link["claim"])]
            evidence.extend((s,"chosen_address","source_address",sites[r]["aid"])
                            for s,r in (("left",a),("right",b)) if sites[r]["aid"])
            if direct and sites[a]["pc"] and sites[b]["pc"] and not same_premises:
                evidence.extend((s,"conflicting_claim","source_address",sites[r]["aid"])
                                for s,r in (("left",a),("right",b)) if sites[r]["aid"])
            if not direct:
                evidence.extend((s,"supporting_assertion","source_relationship",claim)
                                for s,r in (("left",a),("right",b)) for claim in parent_claims[r])
            decision(w,"location_identity_link",a,b,None,"accepted" if accepted else "ambiguous" if ambiguous else "withheld",
                     reason,SITE_RULE,evidence)
            if accepted:
                graph.join(a,b)
                basis = "source_cross_reference" if direct else reason
                site_basis[b] = basis
                if direct or a not in site_basis:
                    site_basis[a] = basis
    groups=defaultdict(list)
    for unit in graph.groups():
        anchor=min(unit,key=lambda r:(sites[r]["ns"]!="ods",sites[r]["ns"] not in ("phs_hospital","phs_practice"),
                                     sites[r]["ns"] == "hsc_seed_site",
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
            have_name=any(sites[r]["norm"] for r in records)
            have_postcode=any(sites[r]["pc"] for r in records)
            invalid=any(sites[r]["postcode_status"]=="invalid" for r in records)
            reason=("no_complete_pair" if have_name and have_postcode else "missing_name" if not have_name
                    else "invalid_postcode" if invalid else "missing_postcode")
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
    selection_stages(db)
    writer=Writer(db)
    mapping,nhs_crosswalks=organisations(db,writer,enable_address)
    locations(db,writer,mapping,nhs_crosswalks)
    writer.flush()
