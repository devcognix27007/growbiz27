import pytest

from tests.conftest import signup

pytestmark = pytest.mark.asyncio


def base(u):
    return f"/workspaces/{u['ws']}/crm"


async def test_default_pipeline_created_on_signup(client):
    u = await signup(client)
    ps = (await client.get(f"{base(u)}/pipelines", headers=u["headers"])).json()
    assert len(ps) == 1 and ps[0]["is_default"]
    kinds = [s["kind"] for s in ps[0]["stages"]]
    assert kinds.count("won") == 1 and kinds.count("lost") == 1


async def test_export_pipeline_for_manufacturer_client(client):
    agency = await signup(client, org_type="agency")
    cid = (await client.post(f"/workspaces/{agency['ws']}/clients", headers=agency["headers"],
                             json={"name": "Hubli Castings", "industry_pack": "manufacturer"})).json()["id"]
    ps = (await client.get(f"/workspaces/{cid}/crm/pipelines", headers=agency["headers"])).json()
    assert ps[0]["name"] == "Export sales"
    assert [s["name"] for s in ps[0]["stages"]][:3] == ["Inquiry", "Qualified", "Quotation sent"]


async def test_company_contact_crud_and_phone_normalisation(client):
    u = await signup(client)
    h = u["headers"]
    c = await client.post(f"{base(u)}/companies", headers=h, json={"name": "Shree Textiles", "domain": "https://www.ShreeTex.in/about",
                                                                  "gstin": "29ABCDE1234F1Z5", "country": "in"})
    assert c.status_code == 201, c.text
    comp = c.json()
    assert comp["domain"] == "shreetex.in" and comp["country"] == "IN"
    r = await client.post(f"{base(u)}/contacts", headers=h, json={"first_name": "Ravi", "last_name": "Patil", "phone": "098450 12345",
                                                                 "email": "ravi@shreetex.in", "company_id": comp["id"]})
    assert r.status_code == 201, r.text
    ct = r.json()
    assert ct["phone"] == "+919845012345" and ct["lifecycle"] == "lead"
    # duplicates by phone (any format) and email are refused
    assert (await client.post(f"{base(u)}/contacts", headers=h, json={"first_name": "X", "phone": "+91 98450-12345"})).status_code == 409
    assert (await client.post(f"{base(u)}/contacts", headers=h, json={"first_name": "X", "email": "RAVI@shreetex.in"})).status_code == 409
    assert (await client.post(f"{base(u)}/contacts", headers=h, json={"first_name": "X", "phone": "12"})).status_code == 422
    # search + filters
    lst = (await client.get(f"{base(u)}/contacts", headers=h, params={"q": "ravi"})).json()
    assert lst["total"] == 1
    p = await client.patch(f"{base(u)}/contacts/{ct['id']}", headers=h, json={"lifecycle": "customer", "tags": ["vip"]})
    assert p.json()["lifecycle"] == "customer"
    assert (await client.get(f"{base(u)}/contacts", headers=h, params={"tag": "vip"})).json()["total"] == 1
    full = (await client.get(f"{base(u)}/companies/{comp['id']}", headers=h)).json()
    assert [x["first_name"] for x in full["contacts"]] == ["Ravi"]


async def test_custom_fields(client):
    u = await signup(client)
    h = u["headers"]
    assert (await client.post(f"{base(u)}/fields", headers=h, json={"entity": "contact", "key": "hs_code", "label": "HS code",
                                                                    "type": "text"})).status_code == 201
    assert (await client.post(f"{base(u)}/fields", headers=h, json={"entity": "deal", "key": "incoterm", "label": "Incoterm",
                                                                    "type": "select", "options": ["FOB", "CIF", "EXW"]})).status_code == 201
    ok = await client.post(f"{base(u)}/contacts", headers=h, json={"first_name": "A", "email": "a@x.com", "custom": {"hs_code": "5208"}})
    assert ok.status_code == 201 and ok.json()["custom"] == {"hs_code": "5208"}
    assert (await client.post(f"{base(u)}/contacts", headers=h, json={"first_name": "B", "email": "b@x.com",
                                                                      "custom": {"nope": 1}})).status_code == 422
    assert (await client.post(f"{base(u)}/deals", headers=h, json={"title": "D", "custom": {"incoterm": "DDP"}})).status_code == 422
    assert (await client.post(f"{base(u)}/deals", headers=h, json={"title": "D", "custom": {"incoterm": "FOB"}})).status_code == 201


async def test_deal_flow_board_and_forecast(client):
    u = await signup(client)
    h = u["headers"]
    stages = (await client.get(f"{base(u)}/pipelines", headers=h)).json()[0]["stages"]
    won = next(s for s in stages if s["kind"] == "won")
    lost = next(s for s in stages if s["kind"] == "lost")
    d1 = (await client.post(f"{base(u)}/deals", headers=h, json={"title": "Cotton yarn 20t", "value": 500000})).json()
    d2 = (await client.post(f"{base(u)}/deals", headers=h, json={"title": "Denim 5k m", "value": 200000})).json()
    assert d1["status"] == "open" and d1["stage_id"] == stages[0]["id"]
    board = (await client.get(f"{base(u)}/deals/board", headers=h)).json()
    assert board["open_pipeline_value"] == 700000
    assert board["forecast"] == round(700000 * stages[0]["probability"] / 100, 2)
    # win one, lose one (lost needs a reason)
    w = await client.patch(f"{base(u)}/deals/{d1['id']}", headers=h, json={"stage_id": won["id"]})
    assert w.json()["status"] == "won" and w.json()["closed_at"]
    assert (await client.patch(f"{base(u)}/deals/{d2['id']}", headers=h, json={"stage_id": lost["id"]})).status_code == 422
    lo = await client.patch(f"{base(u)}/deals/{d2['id']}", headers=h, json={"stage_id": lost["id"], "lost_reason": "Price"})
    assert lo.json()["status"] == "lost"
    detail = (await client.get(f"{base(u)}/deals/{d1['id']}", headers=h)).json()
    assert detail["activities"][0]["type"] == "system"
    assert (await client.get(f"{base(u)}/deals", headers=h, params={"status": "won"})).json()["total"] == 1


async def test_tasks(client):
    u = await signup(client)
    h = u["headers"]
    ct = (await client.post(f"{base(u)}/contacts", headers=h, json={"first_name": "T", "email": "t@x.com"})).json()
    assert (await client.post(f"{base(u)}/activities", headers=h, json={"type": "note", "body": "no link"})).status_code == 422
    t = (await client.post(f"{base(u)}/activities", headers=h, json={"type": "task", "subject": "Send quotation",
                                                                    "contact_id": ct["id"], "due_at": "2026-12-10T10:00:00+05:30"})).json()
    assert [x["id"] for x in (await client.get(f"{base(u)}/tasks", headers=h)).json()] == [t["id"]]
    assert (await client.post(f"{base(u)}/tasks/{t['id']}/done", headers=h)).json()["done_at"]
    assert (await client.get(f"{base(u)}/tasks", headers=h)).json() == []


async def test_csv_import_with_dedupe_and_errors(client):
    u = await signup(client)
    h = u["headers"]
    csv_text = (
        "Name,Mobile,Email,Company,Designation,City\n"
        "Anil Kumar,9845012345,anil@kirtiexports.com,Kirti Exports,Owner,Hubballi\n"
        "Sunita Rao,+91 98860 11111,,Kirti Exports,Purchase,Hubballi\n"
        "Bad Phone,123,,,,\n"
        "Anil K,98450 12345,,,,\n"
    )
    r = await client.post(f"{base(u)}/import/contacts", headers=h, files={"file": ("leads.csv", csv_text, "text/csv")})
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["created"], out["skipped"], out["error_count"]) == (2, 1, 1)
    assert out["errors"][0]["row"] == 4
    comps = (await client.get(f"{base(u)}/companies", headers=h)).json()
    assert comps["total"] == 1 and comps["items"][0]["name"] == "Kirti Exports"
    # update mode merges
    r2 = await client.post(f"{base(u)}/import/contacts", headers=h, params={"on_duplicate": "update"},
                           files={"file": ("l.csv", "Name,Phone,Tags\nAnil Kumar,9845012345,export;priority\n", "text/csv")})
    assert r2.json()["updated"] == 1
    anil = (await client.get(f"{base(u)}/contacts", headers=h, params={"q": "anil"})).json()["items"][0]
    assert set(anil["tags"]) == {"export", "priority"}
    # missing required columns
    bad = await client.post(f"{base(u)}/import/contacts", headers=h, files={"file": ("x.csv", "Foo,Bar\n1,2\n", "text/csv")})
    assert bad.status_code == 422


async def test_crm_roles(client):
    owner = await signup(client)
    inv = (await client.post(f"/workspaces/{owner['ws']}/invitations", headers=owner["headers"],
                             json={"email": "viewer@example.com", "role": "viewer"})).json()
    viewer = await signup(client, email="viewer@example.com")
    await client.post("/invitations/accept", headers=viewer["headers"], json={"token": inv["token"]})
    vh = viewer["headers"]
    assert (await client.get(f"{base(owner)}/contacts", headers=vh)).status_code == 200
    assert (await client.post(f"{base(owner)}/contacts", headers=vh, json={"first_name": "x", "email": "x@x.com"})).status_code == 403
    assert (await client.post(f"{base(owner)}/fields", headers=vh, json={"entity": "contact", "key": "k", "label": "k",
                                                                         "type": "text"})).status_code == 403


async def test_crm_cross_tenant_isolation(client):
    a = await signup(client, org_name="A")
    b = await signup(client, org_name="B")
    comp = (await client.post(f"{base(a)}/companies", headers=a["headers"], json={"name": "A's secret buyer"})).json()
    ct = (await client.post(f"{base(a)}/contacts", headers=a["headers"], json={"first_name": "Secret", "email": "s@a.com"})).json()
    # B can't reach A's workspace at all
    assert (await client.get(f"{base(a)}/contacts", headers=b["headers"])).status_code == 404
    # B can't read A's records through B's own workspace either (RLS)
    assert (await client.get(f"{base(b)}/contacts/{ct['id']}", headers=b["headers"])).status_code == 404
    assert (await client.get(f"{base(b)}/companies", headers=b["headers"])).json()["total"] == 0
    # B can't link its rows to A's records (same-workspace trigger)
    r = await client.post(f"{base(b)}/contacts", headers=b["headers"], json={"first_name": "Spy", "email": "spy@b.com",
                                                                            "company_id": comp["id"]})
    assert r.status_code == 422
    r = await client.post(f"{base(b)}/activities", headers=b["headers"], json={"type": "note", "contact_id": ct["id"], "body": "x"})
    assert r.status_code == 422
    # B can't patch/delete A's rows
    assert (await client.patch(f"{base(b)}/contacts/{ct['id']}", headers=b["headers"], json={"first_name": "Hacked"})).status_code == 404
    assert (await client.delete(f"{base(b)}/companies/{comp['id']}", headers=b["headers"])).status_code == 404
