local root = (arg[0]:match('^(.*[/\\])') or './') .. '../../'
package.path = root .. 'plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
local Xmp = require 'Xmp'
local Params, XmpEdit = require 'Params', require 'XmpEdit'
local count = 0
local function test(name, fn)
    fn(); count = count + 1; print('PASS ' .. name)
end
local function read(path)
    local f = assert(io.open(path, 'rb')); local s = assert(f:read('*a')); assert(f:close()); return s
end
local function rejects(fn) assert(not pcall(fn), 'expected rejection') end
local edits = { {param='Exposure2012', value=0.35}, {param='Highlights2012', value=-45}, {param='Sharpness', value=72} }
for _, fixture in ipairs({'preset-1.xmp', 'preset-2.xmp'}) do
    test(fixture .. ': three-field disk round trip, exact bytes elsewhere', function()
        local path = root .. 'tests/fixtures/' .. fixture
        local original = read(path)
        local values = Xmp.parse(original)
        assert(type(values.Exposure2012) == 'number')
        local result = Xmp.merge(original, edits)
        local expected = original
        for _, edit in ipairs(edits) do
            local n
            expected, n = expected:gsub('(crs:' .. edit.param .. '=")[^"]*(")', function(a,b)
                return a .. tostring(edit.value) .. b
            end)
            assert(n == 1)
        end
        assert(result == expected, 'bytes outside the three value spans changed')
        local temp = root .. 'tests/.curve-roundtrip-' .. fixture .. '.tmp'
        assert(not io.open(temp, 'rb'), 'test temporary path already exists')
        local ok, err = pcall(function()
            local f = assert(io.open(temp, 'wb')); assert(f:write(result)); assert(f:close())
            local reparsed = Xmp.parse(read(temp))
            for _, edit in ipairs(edits) do assert(reparsed[edit.param] == edit.value) end
        end)
        os.remove(temp)
        assert(ok, err)
        assert(read(path) == original, 'fixture was modified')
        assert(Xmp.merge(result, edits) == result, 'merge is not idempotent')
        assert(Xmp.merge(original, {}) == original)
    end)
end
local function doc(body)
    return '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        .. body .. '</rdf:RDF></x:xmpmeta>'
end
local ns = ' xmlns:crs="' .. Xmp.namespace .. '"'
test('new sidecar and Temperature mapping target', function()
    local xml = Xmp.merge(Xmp.newDocument('15.4'), {{param='Temperature',value=6200}})
    assert(Xmp.parse(xml).Temperature == 6200)
    assert(not xml:find('crs:Temp='))
end)
test('child fields, nested fields and comments are not mistaken for globals', function()
    local xml = doc('<rdf:Description rdf:about=""' .. ns .. '><crs:Exposure2012> +1.20 </crs:Exposure2012>'
        .. '<!-- crs:Exposure2012="99" --><crs:Mask><rdf:Description crs:Exposure2012="99"/></crs:Mask></rdf:Description>')
    local out = Xmp.merge(xml, {{param='Exposure2012',value=-0.25}})
    assert(out == xml:gsub('>%s%+1.20%s<', '> -0.25 <'))
    assert(Xmp.parse(out).Exposure2012 == -0.25)
end)
test('self closing, CRLF, single quotes and escaped metadata', function()
    local xml = doc("<rdf:Description rdf:about=''" .. ns .. "\r\n crs:Exposure2012 = '+0.50' note='a &amp; b > c'/>")
    local out = Xmp.merge(xml, {{param='Exposure2012',value=1}, {param='Texture',value=12}})
    assert(out:find("note='a &amp; b > c'", 1, true))
    assert(out:find('\r\n   crs:Texture="12"', 1, true))
    assert(Xmp.parse(out).Texture == 12)
end)
test('namespace inherited or added; alternate prefixes', function()
    local xml = doc('<rdf:Description rdf:about=""/>')
    assert(Xmp.parse(Xmp.merge(xml, {{param='Sharpness',value=50}})).Sharpness == 50)
    xml = doc('<rdf:Description xmlns:c="' .. Xmp.namespace .. '" c:Sharpness="12"/>')
    assert(Xmp.merge(xml, {{param='Sharpness',value=13}}) == xml:gsub('"12"', '"13"'))
end)
test('ambiguous, duplicate, malformed and complex edits fail closed', function()
    rejects(function() Xmp.parse(doc('<rdf:Description/><rdf:Description/>')) end)
    rejects(function() Xmp.parse(doc('<rdf:Description' .. ns .. ' crs:Sharpness="1"><crs:Sharpness>2</crs:Sharpness></rdf:Description>')) end)
    rejects(function() Xmp.parse('<rdf:Description') end)
    rejects(function() Xmp.parse('<!DOCTYPE x>' .. Xmp.newDocument()) end)
    rejects(function() Xmp.merge(Xmp.newDocument(), {{param='x" evil',value=1}}) end)
    rejects(function() Xmp.merge(Xmp.newDocument(), {{param='Sharpness',value=0/0}}) end)
    rejects(function() Xmp.merge(doc('<rdf:Description' .. ns .. '><crs:Curve><rdf:Seq/></crs:Curve></rdf:Description>'), {{param='Curve',value=1}}) end)
end)
for i=14,#Params.list do
    local def=Params.list[i]
    test('A mapped attribute and element round trip changes only value bytes: '..def.name, function()
        for _,element in ipairs({false,true}) do
            local scalar=element and ('<c:'..def.name..'> +0 </c:'..def.name..'>') or ''
            local attr=not element and (' c:'..def.name.." = '+0'") or ''
            local xml=doc('<rdf:Description xmlns:c="'..Xmp.namespace..'" note="keep &amp; this"'..attr..'>'
                ..scalar..'<c:Mask><rdf:Description c:'..def.name..'="99"/></c:Mask>'
                ..'<!-- c:'..def.name..'="do not edit" --><c:FutureScalar>7</c:FutureScalar></rdf:Description>')
            local settings,fields=XmpEdit.toSettings({{param=def.name,value=1}},{[def.sdk]=0})
            assert(settings[def.sdk]==1 and #fields==1 and fields[1].param==def.name)
            local out=Xmp.merge(xml,fields)
            assert(out==xml:gsub('%+0','1') and Xmp.parse(out)[def.name]==1)
            assert(Xmp.merge(out,fields)==out and Xmp.merge(xml,{})==xml)
            assert(Xmp.parse(out).FutureScalar==7)
        end
    end)
    test('A insertion fills only the requested missing XMP field: '..def.name, function()
        local xml=Xmp.newDocument('15.4')
        assert(Xmp.parse(xml)[def.name]==nil)
        local _,fields=XmpEdit.toSettings({{param=def.name,value=1}},{[def.sdk]=0})
        local out=Xmp.merge(xml,fields); local values=Xmp.parse(out)
        assert(values[def.name]==1 and Xmp.merge(out,fields)==out)
        assert(out:gsub('\n   crs:'..def.name..'="1"','')==xml)
        for _,other in ipairs(Params.list) do
            if other.name~=def.name then assert(values[other.xmp]==nil) end
        end
    end)
    test('A duplicate, complex and nonfinite XMP edits fail closed: '..def.name, function()
        local xml=doc('<rdf:Description'..ns..'><crs:'..def.name..'><rdf:Seq/></crs:'..def.name..'></rdf:Description>')
        assert(Xmp.parse(xml)[def.name]==nil)
        rejects(function() Xmp.merge(xml,{{param=def.name,value=1}}) end)
        rejects(function() Xmp.merge(Xmp.newDocument(),{{param=def.name,value=1},{param=def.name,value=2}}) end)
        for _,value in ipairs({0/0,math.huge,-math.huge,false,{}}) do
            rejects(function() Xmp.merge(Xmp.newDocument(),{{param=def.name,value=value}}) end)
        end
        rejects(function() Xmp.parse(doc('<rdf:Description'..ns..' crs:'..def.name..'="1"><crs:'
            ..def.name..'>2</crs:'..def.name..'></rdf:Description>')) end)
    end)
end
local Json = require 'Json'
local function curveElement(name, points)
    return '<crs:'..name..'><rdf:Seq>'..points..'</rdf:Seq></crs:'..name..'>'
end
local identity = '<rdf:li>0, 0</rdf:li><rdf:li>255, 255</rdf:li>'
for _, def in ipairs(Params.curves) do
    test('B curve insertion and replacement, independent channels: '..def.name, function()
        for _, xml in ipairs({Xmp.newDocument('15.4'), doc('<rdf:Description/>'),
            doc('<rdf:Description'..ns..'/>'), doc('<rdf:Description'..ns..'>'
                ..curveElement(def.name,identity)..'</rdf:Description>')}) do
            local value={0,0,64.125,50.123456789,192,205,255,255}
            local out=Xmp.merge(xml,{{param=def.name,value=value}})
            local parsed=Xmp.parse(out)
            assert(Params.curveEqual(parsed[def.name],value) and Json.isArray(parsed[def.name]))
            assert(parsed.ToneCurveName2012=='Custom' and out:find('<rdf:li>0, 0</rdf:li>',1,true))
            for _, other in ipairs(Params.curves) do if other~=def then assert(parsed[other.name]==nil) end end
            assert(Xmp.merge(out,{{param=def.name,value=value}})==out)
        end
    end)
    test('B replacement changes no bytes outside requested curve and derived name: '..def.name, function()
        local body=''
        for _, other in ipairs(Params.curves) do body=body..curveElement(other.name,identity) end
        local xml=doc('<rdf:Description'..ns..' crs:ToneCurveName2012="Linear" crs:Exposure2012="0">'
            ..'<!-- untouched --><crs:Future><rdf:Seq><rdf:li>opaque</rdf:li></rdf:Seq></crs:Future>'
            ..body..'</rdf:Description>')
        local out=Xmp.merge(xml,{{param=def.name,value={0,0,100,90,255,255}}})
        local first,last=assert(xml:find(curveElement(def.name,identity),1,true))
        local a,b=out:find('<crs:'..def.name..' ',1,true),out:find('</crs:'..def.name..'>',1,true)
        b=b+#('</crs:'..def.name..'>')-1
        assert(out:sub(1,a-1)==xml:sub(1,first-1):gsub('"Linear"','"Custom"'))
        assert(out:sub(b+1)==xml:sub(last+1))
        assert(Xmp.merge(xml,{})==xml)
        local scalar=Xmp.merge(xml,{{param='Exposure2012',value=1}})
        assert(scalar==xml:gsub('crs:Exposure2012="0"','crs:Exposure2012="1"'))
    end)
    test('B namespace-aware parsing and same-value name derivation: '..def.name, function()
        local xml=doc('<rdf:Description xmlns:c="'..Xmp.namespace..'" c:ToneCurveName2012="Linear">'
            ..'<c:'..def.name..'><r:Seq xmlns:r="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            ..'<r:li> 0, 0 </r:li><r:li>2.55e2, +255.0</r:li></r:Seq></c:'..def.name..'></rdf:Description>')
        local out=Xmp.merge(xml,{{param=def.name,value={0,0,255,255}}})
        assert(out==xml:gsub('"Linear"','"Custom"'))
        assert(Params.curveEqual(Xmp.parse(out)[def.name],{0,0,255,255}))
        rejects(function() Xmp.merge(xml,{{param=def.name,value={0,0,255,255}},{param='ToneCurveName2012',value='Linear'}}) end)
    end)
    for i, points in ipairs({'',
        '<rdf:li>0, 0</rdf:li><rdf:li>255</rdf:li>',
        '<rdf:li>0, false</rdf:li><rdf:li>255,255</rdf:li>',
        '<rdf:li>0,0</rdf:li><rdf:li>255,NaN</rdf:li>',
        '<rdf:li>0,0</rdf:li><rdf:li>255,1e999</rdf:li>',
        '<rdf:li><rdf:Seq>'..identity..'</rdf:Seq></rdf:li>', identity..'mixed',
        '<rdf:li rdf:resource="0,0"/>'..identity, (identity:gsub('rdf:li','bad:li'))}) do
        test('B rejects malformed RDF curve '..def.name..'/'..i, function()
            local xml=doc('<rdf:Description'..ns..'>'..curveElement(def.name,points)..'</rdf:Description>')
            rejects(function() Xmp.parse(xml) end)
            rejects(function() Xmp.merge(xml,{{param=def.name,value={0,0,255,255}}}) end)
        end)
    end
    test('B curve cannot be represented as scalar, Bag, duplicate or arbitrary table: '..def.name, function()
        for _,body in ipairs({'<rdf:Description'..ns..' crs:'..def.name..'="0,0 255,255"/>',
            '<rdf:Description'..ns..'><crs:'..def.name..'>0,0 255,255</crs:'..def.name..'></rdf:Description>',
            '<rdf:Description'..ns..'>'..curveElement(def.name,identity):gsub('rdf:Seq','rdf:Bag')..'</rdf:Description>',
            '<rdf:Description'..ns..'>'..curveElement(def.name,identity):rep(2)..'</rdf:Description>'}) do
            rejects(function() Xmp.parse(doc(body)) end)
        end
        for _,value in ipairs({'0,0 255,255',false,{},{{0,0},{255,255}},{0,0,255,255,extra=1}}) do
            rejects(function() Xmp.merge(Xmp.newDocument(),{{param=def.name,value=value}}) end)
        end
    end)
end
local historical={{1,1,255,255},{0,0,254,255},{0,0,0,2,255,255},{0,0,1,20,2,10,255,255},
    {0,0},{-1,0,256,255},{0,0,20,10,10,20,255,255},{}}
for i=0,64 do historical[#historical][2*i+1]=i; historical[#historical][2*i+2]=i end
for _,def in ipairs(Params.curves) do
    for index,v in ipairs(historical) do
        test('D31 XMP history permits scalar preservation and valid target replacement '..def.name..'/'..index,function()
            assert(Params.validateSdkCurve(v) and not Params.validateCurve(v))
            rejects(function() Xmp.merge(Xmp.newDocument(),{{param=def.name,value=v}}) end)
            local points=''
            for i=1,#v,2 do points=points..'<rdf:li>'..v[i]..', '..v[i+1]..'</rdf:li>' end
            local xml=doc('<rdf:Description'..ns..' crs:Dehaze="0" crs:ToneCurveName2012="Legacy">'
                ..curveElement(def.name,points)..'</rdf:Description>')
            local parsed=Xmp.parse(xml); local current=Params.current(parsed)
            assert(Json.encode(current[def.name])==Json.encode(v))
            assert(current[def.name]~=parsed[def.name] and Params.curveEqual(current[def.name],v))
            assert(Xmp.merge(xml,{})==xml)
            local changed=Xmp.merge(xml,{{param='Dehaze',value=1}})
            assert(changed==xml:gsub('crs:Dehaze="0"','crs:Dehaze="1"'))
            assert(Json.encode(Xmp.parse(changed)[def.name])==Json.encode(v))
            assert(Xmp.parse(changed).ToneCurveName2012=='Legacy')
            local target={0,0,100,90,255,255}
            local plan={analysis='replace requested historical curve',confidence='high',
                edits=Json.array({{param=def.name,value=target}})}
            local accepted,warnings=XmpEdit.validate(plan,current,parsed)
            assert(#accepted==1 and #warnings==0)
            local settings,fields=XmpEdit.toSettings(accepted,parsed)
            assert(Params.curveEqual(settings[def.name],target) and settings.ToneCurveName2012=='Custom')
            local replaced=Xmp.merge(xml,fields)
            local values=Xmp.parse(replaced)
            assert(Params.curveEqual(values[def.name],target) and values.ToneCurveName2012=='Custom' and values.Dehaze==0)
            assert(Xmp.merge(replaced,fields)==replaced and Json.encode(parsed[def.name])==Json.encode(v))
            local first,last=assert(xml:find(curveElement(def.name,points),1,true))
            local a,b=replaced:find('<crs:'..def.name..' ',1,true),assert(replaced:find('</crs:'..def.name..'>',1,true))
            b=b+#('</crs:'..def.name..'>')-1
            assert(replaced:sub(1,a-1)==xml:sub(1,first-1):gsub('"Legacy"','"Custom"'))
            assert(replaced:sub(b+1)==xml:sub(last+1))
            for _,other in ipairs(Params.curves) do if other~=def then assert(values[other.name]==nil) end end
            rejects(function() Xmp.merge(xml,{{param=def.name,value=v}}) end)
        end)
    end
end
for _,def in ipairs(Params.curves) do
    for index,target in ipairs({{0,1,255,255},{0,0,255,254},{0,24,128,140,255,255},{0,0,128,100,255,230}}) do
        test('P0-2 free Y XML exact roundtrip '..def.name..'/'..index,function()
            local original=doc('<rdf:Description'..ns..' crs:Dehaze="7" crs:ToneCurveName2012="Linear">'
                ..curveElement(def.name,identity)..'</rdf:Description>')
            local out=Xmp.merge(original,{{param=def.name,value=target}})
            local parsed=Xmp.parse(out)
            assert(Params.validateCurve(target) and Params.curveEqual(parsed[def.name],target))
            assert(parsed.Dehaze==7 and parsed.ToneCurveName2012=='Custom')
            assert(Xmp.merge(out,{{param=def.name,value=target}})==out)
            for _,other in ipairs(Params.curves) do if other~=def then assert(parsed[other.name]==nil) end end
        end)
    end
end
test('B four channels together roundtrip at 64-point budget and tolerance',function()
    local edits={}
    for index,def in ipairs(Params.curves) do
        local v={}
        for i=0,63 do v[#v+1]=i*255/63; v[#v+1]=(i/63)^index*255 end
        edits[#edits+1]={param=def.name,value=v}
    end
    local xml=Xmp.merge(Xmp.newDocument(),edits); local values=Xmp.parse(xml)
    for _,edit in ipairs(edits) do assert(Params.curveEqual(values[edit.param],edit.value)) end
    edits[1].value[4]=edits[1].value[4]+0.0000005
    assert(Xmp.merge(xml,edits)==xml)
    edits[1].value[4]=edits[1].value[4]+0.00001
    assert(Xmp.merge(xml,edits)~=xml)
end)
test('B XMP edit container rejects sparse/mixed lists and over-budget input',function()
    local edit={param='ToneCurvePV2012',value={0,0,255,255}}
    for _,edits in ipairs({{[2]=edit},{edit,extra=true},'bad',{{param='ToneCurvePV2012',value=edit.value,extra=true}}}) do
        rejects(function() Xmp.merge(Xmp.newDocument(),edits) end)
    end
    local edits={}; for i=1,65 do edits[i]=edit end
    rejects(function() Xmp.merge(Xmp.newDocument(),edits) end)
end)
test('B real filesystem atomic curve replacement, exact backup, no staging residue',function()
    local path=root..'tests/.curve-atomic-roundtrip.xmp'
    assert(not io.open(path,'rb') and not io.open(path..'.bak','rb'),'test path already exists')
    local function exists(p) local f=io.open(p,'rb'); if f then f:close(); return 'file' end end
    local previousImport,previousWin=import,WIN_ENV
    local ns={LrFileUtils={exists=exists,delete=os.remove,move=function(a,b)
        assert(not exists(b),'SDK move cannot replace'); return os.rename(a,b)
    end},LrDate={currentTime=function() return 0 end},LrTasks={pcall=pcall},LrPathUtils={}}
    _G.import=function(name) return assert(ns[name]) end
    _G.WIN_ENV=false
    local Sidecar=require 'Sidecar'
    local tx
    local ok,err=pcall(function()
        local edits={}; for _,def in ipairs(Params.curves) do edits[#edits+1]={param=def.name,value={0,0,255,255}} end
        local original=Xmp.merge(Xmp.newDocument(),edits)
        local f=assert(io.open(path,'wb')); assert(f:write(original)); assert(f:close())
        for i,edit in ipairs(edits) do edit.value={0,0,100,80+i,255,255} end
        local updated=Xmp.merge(original,edits)
        local oldHandle=assert(io.open(path,'rb'))
        tx=Sidecar.prepare(path,original,updated,true)
        local staged=tx.staged
        assert(Sidecar.read(path)==original and Sidecar.read(path..'.bak')==original)
        assert(Sidecar.commit(tx)==nil)
        local oldBytes=oldHandle:read('*a'); assert(oldHandle:close())
        assert(oldBytes==original,'open reader must retain the old inode during atomic replacement')
        assert(Sidecar.read(path)==updated and Sidecar.read(path..'.bak')==original and not exists(staged))
        local parsed=Xmp.parse(Sidecar.read(path))
        for _,edit in ipairs(edits) do assert(Params.curveEqual(parsed[edit.param],edit.value)) end
    end)
    if tx then Sidecar.discard(tx) end
    os.remove(path); os.remove(path..'.bak')
    _G.import,_G.WIN_ENV=previousImport,previousWin
    assert(ok,err)
end)
test('P11 real LR sandbox creates and replaces four-channel curves without os.rename',function()
    local path=root..'tests/.curve-sandbox-roundtrip.xmp'
    assert(not io.open(path,'rb') and not io.open(path..'.bak','rb'),'test path already exists')
    local realOs=os
    local realRename,realRemove=realOs.rename,realOs.remove
    local previousImport,previousWin=import,WIN_ENV
    local function exists(p) local f=io.open(p,'rb'); if f then f:close(); return 'file' end end
    local previousPath,stagedPath
    local ns={LrFileUtils={exists=exists,delete=realRemove,move=function(a,b)
        assert(not exists(b),'SDK move cannot replace')
        if b:find('.previous',1,true) then previousPath=b end
        return realRename(a,b)
    end},LrDate={currentTime=function() return 0 end},LrTasks={pcall=pcall},LrPathUtils={}}
    _G.import=function(name) return assert(ns[name]) end
    _G.WIN_ENV=false
    package.loaded.Sidecar=nil
    local Sidecar=require 'Sidecar'
    local ok,err=pcall(function()
        for _,mode in ipairs({'rename-nil','os-nil'}) do
            for _,existing in ipairs({false,true}) do
                _G.os=realOs; realOs.rename=realRename
                realRemove(path); realRemove(path..'.bak')
                previousPath,stagedPath=nil,nil
                local edits={}; for _,def in ipairs(Params.curves) do
                    edits[#edits+1]={param=def.name,value={0,0,255,255}}
                end
                local original
                if existing then
                    original=Xmp.merge(Xmp.newDocument(),edits)
                    local f=assert(io.open(path,'wb')); assert(f:write(original)); assert(f:close())
                end
                for i,edit in ipairs(edits) do edit.value={0,1,100,80+i,255,254} end
                local updated=Xmp.merge(original or Xmp.newDocument(),edits)
                if mode=='rename-nil' then realOs.rename=nil else _G.os=nil end
                local tx=Sidecar.prepare(path,original,updated,true)
                stagedPath=tx.staged
                assert(Sidecar.read(path)==original)
                assert(Sidecar.read(path..'.bak')==original)
                assert(Sidecar.commit(tx)==nil)
                assert(Sidecar.read(path)==updated and not exists(stagedPath))
                if existing then
                    assert(previousPath and not exists(previousPath),'protected old copy must be cleaned')
                else
                    assert(not previousPath and Sidecar.read(path..'.bak')==nil)
                end
                local parsed=Xmp.parse(Sidecar.read(path))
                for _,edit in ipairs(edits) do assert(Params.curveEqual(parsed[edit.param],edit.value)) end
            end
        end
    end)
    _G.os=realOs; realOs.rename=realRename
    realRemove(path); realRemove(path..'.bak')
    if previousPath then realRemove(previousPath) end
    if stagedPath then realRemove(stagedPath) end
    _G.import,_G.WIN_ENV=previousImport,previousWin
    assert(ok,err)
end)
for _,spec in ipairs({{'ConvertToGrayscale',true,false,'False'}, {'ConvertToGrayscale',false,true,'True'},
    {'LensProfileEnable',0,1,'1'}, {'AutoLateralCA',1,0,'0'},
    {'CameraProfile','Adobe Color','A&B <C> "D" \'E\'','A&amp;B &lt;C&gt; &quot;D&quot; &apos;E&apos;'},
    {'CameraProfile','01','1','1'}}) do
    test('P8 exact mode XML serialization and escaping: '..spec[1]..'/'..spec[4],function()
        local name,old,target,encoded=unpack(spec)
        local settings,fields=XmpEdit.toSettings({{param=name,value=target}},{[name]=old})
        assert(settings[name]==target and type(settings[name])==type(target))
        for _,xml in ipairs({Xmp.newDocument(),doc('<rdf:Description'..ns..' crs:'..name..'="01" note="keep"/>'),
            doc('<rdf:Description'..ns..'><crs:'..name..'>01</crs:'..name..'></rdf:Description>')}) do
            local out=Xmp.merge(xml,fields)
            assert(out:find(encoded,1,true) and Xmp.merge(out,fields)==out)
            assert(not out:find('>01<',1,true) and not out:find('="01"',1,true))
            local parsed=Xmp.parse(out)[name]
            assert(parsed==target and type(parsed)==type(target))
        end
    end)
end
test('P8 binary XML targets canonicalize noncanonical numeric text but scalar numbers do not',function()
    for _,name in ipairs({'LensProfileEnable','AutoLateralCA'}) do
        for _,raw in ipairs({'01','1.0','+1','1e0'}) do
            local xml=doc('<rdf:Description'..ns..' crs:'..name..'="'..raw..'"/>')
            local _,fields=XmpEdit.toSettings({{param=name,value=1}},{[name]=0})
            assert(Xmp.merge(xml,fields)==xml:gsub('="'..raw:gsub('([^%w])','%%%1')..'"','="1"'))
        end
    end
    local xml=doc('<rdf:Description'..ns..' crs:Exposure2012="+1.0"/>')
    assert(Xmp.merge(xml,{{param='Exposure2012',value=1}})==xml)
end)
test('P8 relative paired XML writes preserve unrelated metadata and are idempotent',function()
    local original={IncrementalTemperature=0,IncrementalTint=-.25,WhiteBalance='As Shot'}
    local _,fields=XmpEdit.toSettings({{param='IncrementalTemperature',value=-100}},original)
    local xml=doc('<rdf:Description'..ns..' crs:IncrementalTemperature="0" crs:IncrementalTint="-0.25"'
        ..' crs:WhiteBalance="As Shot" note="keep &amp; this"/>')
    local out=Xmp.merge(xml,fields)
    assert(out==xml:gsub('crs:IncrementalTemperature="0"','crs:IncrementalTemperature="-100"'):gsub('As Shot','Custom'))
    local values=Xmp.parse(out)
    assert(values.IncrementalTemperature==-100 and values.IncrementalTint==-.25 and values.WhiteBalance=='Custom')
    assert(values.Temperature==nil and values.Tint==nil and Xmp.merge(out,fields)==out)
end)
for _,spec in ipairs({{'ConvertToGrayscale',false,true,'False','True'},
    {'LensProfileEnable',0,1,'0','1'},{'AutoLateralCA',1,0,'1','0'},
    {'CameraProfile','Old','New','Old','New'},{'CameraProfile','Old','01','Old','01'}}) do
    local name,old,target,oldText,text=unpack(spec)
    for _,padding in ipairs({' ', '\t\r\n ', ''}) do
        test('P8 mode replacement owns full text, not trimmed body: '..name..'/'..text..'/'..#padding,function()
            local before='<c:'..name..'>'..padding..oldText..padding..'</c:'..name..'>'
            local after='<c:'..name..'>'..text..'</c:'..name..'>'
            local prefix='<rdf:Description xmlns:c="'..Xmp.namespace..'" note="keep &amp; this">\r\n '
            local suffix='\r\n <!-- untouched --><c:Future> 01 </c:Future></rdf:Description>'
            local xml=doc(prefix..before..suffix)
            local _,fields=XmpEdit.toSettings({{param=name,value=target}},{[name]=old})
            local out=Xmp.merge(xml,fields)
            assert(out==doc(prefix..after..suffix),'mode text must not retain surrounding whitespace')
            local parsed=Xmp.parse(out)
            assert(parsed[name]==target and type(parsed[name])==type(target),'strict typed mode roundtrip')
            assert(Xmp.merge(xml,{})==xml and Xmp.merge(out,fields)==out)
        end)
    end
end
for _,name in ipairs({'Temperature','Tint','IncrementalTemperature','IncrementalTint'}) do
    test('P8 CRS presence survives opaque and empty representations: '..name,function()
        for _,body in ipairs({'<![CDATA[0]]>','<rdf:Seq><rdf:li>0</rdf:li></rdf:Seq>','',
            ' \t\r\n ','<!-- hidden -->','<?opaque value?>'}) do
            local xml=doc('<rdf:Description xmlns:c="'..Xmp.namespace..'"><c:'..name..'>'
                ..body..'</c:'..name..'></rdf:Description>')
            assert(Xmp.fieldPresence(xml)[name]==true and Xmp.merge(xml,{})==xml)
        end
        local xml=doc('<rdf:Description'..ns..'><crs:'..name..'/></rdf:Description>')
        assert(Xmp.fieldPresence(xml)[name]==true and Xmp.parse(xml)[name]==nil)
        xml=doc('<rdf:Description'..ns..' crs:'..name..'=""/>')
        assert(Xmp.fieldPresence(xml)[name]==true)
        xml=doc('<rdf:Description'..ns..'><crs:Mask><rdf:Description crs:'..name..'="0"/></crs:Mask>'
            ..'<!-- <crs:'..name..'/> --><other:'..name..' xmlns:other="urn:other"/>'
            ..'<crs:'..name..' xmlns:crs="urn:other"/></rdf:Description>')
        assert(Xmp.fieldPresence(xml)[name]==nil,'nested properties, comments and other namespaces are not global CRS')
    end)
end
test('P8 CRS presence keeps ambiguity, duplicate and malformed XML fail-closed',function()
    for _,xml in ipairs({doc('<rdf:Description/><rdf:Description/>'),'<unclosed>',
        doc('<rdf:Description'..ns..' crs:Temperature="0"><crs:Temperature/></rdf:Description>')}) do
        rejects(function() Xmp.fieldPresence(xml) end)
    end
end)
for _,spec in ipairs({{'ConvertToGrayscale','True',true}, {'LensProfileEnable','1',1},
    {'AutoLateralCA','0',0}, {'CameraProfile','01','01'}}) do
    local name,text,target=unpack(spec)
    for _,body in ipairs({'<![CDATA['..text..']]>','<rdf:Seq><rdf:li>'..text..'</rdf:li></rdf:Seq>',
        text..'<!-- comment -->',text..'<?opaque value?>'}) do
        test('P8 opaque mode is unreadable and byte preserved: '..name..'/'..body,function()
            local xml=doc('<rdf:Description'..ns..' crs:Texture="0"><crs:'..name..'>'..body..'</crs:'..name
                ..'></rdf:Description>')
            assert(Xmp.fieldPresence(xml)[name] and Xmp.parse(xml)[name]==nil)
            assert(Params.current(Xmp.parse(xml))[name]==nil and Xmp.merge(xml,{})==xml)
            assert(Xmp.merge(xml,{{param='Texture',value=1}})==xml:gsub('Texture="0"','Texture="1"'))
            rejects(function() Xmp.merge(xml,{{param=name,value=text}}) end)
        end)
    end
    for _,node in ipairs({'<crs:'..name..'/>','<crs:'..name..' rdf:resource="'..text..'"/>',
        '<crs:'..name..' xml:lang="en">'..text..'</crs:'..name..'>',
        '<crs:'..name..' rdf:parseType="Resource">'..text..'</crs:'..name..'>'}) do
        test('P8 self-closing or qualified mode fails closed: '..node,function()
            local xml=doc('<rdf:Description'..ns..' crs:Texture="0">'..node..'</rdf:Description>')
            assert(Xmp.fieldPresence(xml)[name] and Xmp.parse(xml)[name]==nil and Xmp.merge(xml,{})==xml)
            assert(Xmp.merge(xml,{{param='Texture',value=1}})==xml:gsub('Texture="0"','Texture="1"'))
            rejects(function() Xmp.merge(xml,{{param=name,value=text}}) end)
        end)
    end
    for _,raw in ipairs({'',' ',' '..text,text..' ', '\t'..text..'\n','&#32;'..text..'&#32;'}) do
        test('P8 mode whitespace is not trimmed into a valid value: '..name..'/'..raw,function()
            for _,element in ipairs({false,true}) do
                local attr=not element and (' crs:'..name..'="'..raw..'"') or ''
                local body=element and ('<crs:'..name..'>'..raw..'</crs:'..name..'>') or ''
                local xml=doc('<rdf:Description'..ns..' crs:Texture="0"'..attr..'>'..body..'</rdf:Description>')
                assert(Xmp.parse(xml)[name]==nil and Params.current(Xmp.parse(xml))[name]==nil)
                assert(Xmp.merge(xml,{})==xml)
                assert(Xmp.merge(xml,{{param='Texture',value=1}})==xml:gsub('Texture="0"','Texture="1"'))
                local out=Xmp.merge(xml,{{param=name,value=text}})
                assert(Xmp.parse(out)[name]==target and Xmp.merge(out,{{param=name,value=text}})==out)
                assert(out:find(element and ('>'..text..'</crs:'..name..'>') or ('crs:'..name..'="'..text..'"'),1,true))
            end
        end)
    end
end
for _,spec in ipairs({{'ConvertToGrayscale',{'true','false','TRUE','FALSE','1','0','01','1.0'}},
    {'LensProfileEnable',{'True','False','01','00','+1','1.0','1e0','-0','0.0','NaN','Infinity'}},
    {'AutoLateralCA',{'True','False','01','00','+1','1.0','1e0','-0','0.0','NaN','Infinity'}},
    {'CameraProfile',{'&#32;Name','Name&#xA0;','A&#10;B','A&#127;B','&unknown;','A & B','A&bad',
        '&#xD800;','&#x110000;','&#0;','&#xFFFE;','&#x;','&#-1;','&#1e2;',string.rep('a',201)}}}) do
    for _,raw in ipairs(spec[2]) do
        test('P8 strict mode decoder rejects noncanonical or invalid XML text: '..spec[1]..'/'..raw,function()
            for _,element in ipairs({false,true}) do
                local name=spec[1]
                local attr=not element and (' crs:'..name..'="'..raw..'"') or ''
                local body=element and ('<crs:'..name..'>'..raw..'</crs:'..name..'>') or ''
                local xml=doc('<rdf:Description'..ns..' crs:Texture="0"'..attr..'>'..body..'</rdf:Description>')
                assert(Xmp.parse(xml)[name]==nil and Xmp.merge(xml,{})==xml)
                assert(Xmp.merge(xml,{{param='Texture',value=1}})==xml:gsub('Texture="0"','Texture="1"'))
            end
        end)
    end
end
for _,spec in ipairs({{'CameraProfile','01','01'}, {'CameraProfile','1','1'}, {'CameraProfile','1e0','1e0'},
    {'CameraProfile','&#48;&#x31;','01'}, {'CameraProfile','A&amp;B &lt;C&gt; &quot;D&quot; &apos;E&apos;','A&B <C> "D" \'E\''},
    {'CameraProfile','&amp;#32;','&#32;'}, {'CameraProfile','&#x4E2D;&#x1F600;','中'..string.char(240,159,152,128)},
    {'ConvertToGrayscale','Tr&#117;e',true}, {'ConvertToGrayscale','False',false},
    {'LensProfileEnable','&#49;',1}, {'AutoLateralCA','&#48;',0}}) do
    test('P8 strict mode decode preserves profile identity and XML escaping: '..spec[1]..'/'..spec[2],function()
        local name,text,target=unpack(spec)
        for _,xml in ipairs({doc('<rdf:Description'..ns..' crs:'..name..'="'..text..'"/>'),
            doc('<rdf:Description'..ns..'><crs:'..name..'>'..text..'</crs:'..name..'></rdf:Description>')}) do
            local parsed=Xmp.parse(xml)
            assert(parsed[name]==target and type(parsed[name])==type(target) and Params.current(parsed)[name]==target)
            assert(Xmp.merge(xml,{})==xml)
            local _,fields=XmpEdit.toSettings({{param=name,value=target}},{[name]=target})
            local out=Xmp.merge(xml,fields)
            assert(Xmp.parse(out)[name]==target and Xmp.merge(out,fields)==out)
        end
    end)
end
for _,spec in ipairs({{'ConvertToGrayscale',{'true','1',1,false}},
    {'LensProfileEnable',{'01',' 1 ','1.0','+1',true,2,0.9999999999999999}},
    {'AutoLateralCA',{'01',' 0 ','0.0',false,-1,0.9999999999999999}},
    {'CameraProfile',{'',' Name','Name ','A\nB',1,false,string.rep('a',201)}}}) do
    test('P8 merge rejects invalid mode targets before returning staging bytes: '..spec[1],function()
        for _,bad in ipairs(spec[2]) do
            rejects(function() Xmp.merge(Xmp.newDocument(),{{param=spec[1],value=bad}}) end)
        end
    end)
end
test('P8 mode readback mismatch and wrong types fail serialization before staging',function()
    local original=Xmp.parse
    for _,spec in ipairs({{'CameraProfile','01',1},{'ConvertToGrayscale','False','False'},
        {'LensProfileEnable','1',true},{'AutoLateralCA','0',1}}) do
        local name,target,bad=unpack(spec)
        Xmp.parse=function(xml) local parsed=original(xml); parsed[name]=bad; return parsed end
        local ok,err=pcall(Xmp.merge,Xmp.newDocument(),{{param=name,value=target}})
        Xmp.parse=original
        assert(not ok and tostring(err):find('模式序列化',1,true),tostring(err))
    end
end)
print(string.format('XMP: %d tests passed', count))
