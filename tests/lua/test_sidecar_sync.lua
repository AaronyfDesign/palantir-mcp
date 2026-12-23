-- Real SidecarSync, Settings, PhotoContext and Apply; only SDK HTTP/MD5/disk are mocked.
-- No Lightroom, sockets, shell commands, UI or real photo writes.
local root=(arg[0]:match('^(.*[/\\])') or './')..'../../'
package.path=root..'plugins/LRDevelopAgent.lrplugin/?.lua;'..package.path
local Json, Params, Xmp=require 'Json',require 'Params',require 'Xmp'
local MANUAL='侧载已写入；请手动执行「元数据→从文件读取元数据」，并核对 LR。勿重新应用方案。'
local VERIFIED='侧载已写入；目录与文件的已核验参数一致，LR 界面尚未核验，请核对 LR。勿重新应用方案。'
local TOO_LARGE='完整预期参数的 HTTP 请求体超过 64 KiB，未发送自动同步通知；参数未截断。'..MANUAL
local UNKNOWN='自动读回可能已发送，结果尚未确认；请先核对 LR 与侧载，勿重复触发或重新应用方案。'
    ..'核对后再决定是否手动同步。'
local PROTECTED='自动读回已暂停以保护现有编辑；请先核对目录与侧载差异，再决定是否手动同步。勿重新应用方案。'
local realOpen,realEncode=io.open,Json.encode
local function clone(t)
    if type(t)~='table' or t==Json.null then return t end
    local o=Json.isArray(t) and Json.array() or {}
    for k,v in pairs(t) do o[k]=clone(v) end; return o
end
local function pack(...) return {n=select('#',...),...} end
local function protected(fn,...)
    local co=coroutine.create(fn)
    local r=pack(coroutine.resume(co,...))
    while r[1] and coroutine.status(co)~='dead' do
        local args=pack(coroutine.yield(unpack(r,2,r.n)))
        r=pack(coroutine.resume(co,unpack(args,1,args.n)))
    end
    return unpack(r,1,r.n)
end
local function success()
    return {status='parameters_verified',completed=false,catalog_verified=true,
        sidecar_verified=true,dispatched=true,reason='SECRET reason',timing={elapsed=5},message='SECRET message'}
end
local function manual(reason,outcome)
    return {status='manual_sync_required',completed=false,catalog_verified=false,
        sidecar_verified=false,dispatched=false,reason=reason,dispatch_outcome=outcome,message='SECRET message'}
end
local function mock()
    local w={calls={},hashes={},prefs={},headers={status=200},body=Json.encode(success()),
        events={},depth=0,applies=0,writes=0,discards=0,clock=0}
    w.settings={WhiteBalance='Custom',ProcessVersion='15.4',Nested={masks={amount=7},
        curves={{0,0},{255,255}},empty={},enabled=true},FutureSDKSetting='preserved'}
    for _,def in ipairs(Params.list) do w.settings[def.sdk]=0 end
    w.settings.Temperature,w.settings.Tint,w.settings.Sharpness=5500,10,25
    w.path,w.format,w.virtual='/photos/原片 a.NEF','RAW',false
    w.catalog={getPath=function() return '/catalog/main.lrcat' end}
    w.photo={localIdentifier=10}
    w.active,w.target=w.catalog,w.photo
    w.disk={[w.path]='original RAW'}
    w.xml=Xmp.newDocument('15.4')
    w.disk['/photos/原片 a.xmp']=w.xml
    function w:event(name)
        self.events[#self.events+1]=name
        if self.hook then self.hook(name) end
        if self.throwAt==name then error('SECRET '..name,0) end
        if self.yieldAt==name then
            assert(self.depth>0,'SDK yield outside Tasks.pcall')
            coroutine.yield('sdk:'..name)
        end
    end
    function w.photo:getRawMetadata(key)
        w:event('raw:'..key)
        return ({path=w.path,fileFormat=w.format,isVirtualCopy=w.virtual})[key]
    end
    function w.photo:getDevelopSettings() w:event('settings'); return clone(w.settings) end
    local jpeg='\255\216\255\192\000\011\008\000\001\000\001\001\001\017\000\255\217'
    function w.photo:requestJpegThumbnail(_,_,cb) cb(jpeg); return {} end
    function w.photo:applyDevelopSettings(settings)
        w.applies=w.applies+1
        if w.failApply then error('SECRET apply',0) end
        for k,v in pairs(settings) do w.settings[k]=v end
    end
    function w.catalog:getTargetPhoto() w:event('target'); return w.target end
    function w.catalog:getTargetPhotos()
        w:event('targets'); return w.selected or (w.target and {w.target} or {})
    end
    function w.catalog:withWriteAccessDo(_,fn) fn(); return 'executed' end
    local sdk={
        LrTasks={pcall=function(fn,...)
            w.depth=w.depth+1
            local r=pack(protected(fn,...)); w.depth=w.depth-1
            return unpack(r,1,r.n)
        end,sleep=function() error('sync must not sleep or retry',0) end},
        LrPrefs={prefsForPlugin=function() w:event('prefs'); return w.prefs end},
        LrBinding={},LrView={},LrDialogs={},LrFunctionContext={},LrColor=function() return {} end,
        LrApplication={activeCatalog=function() w:event('catalog'); return w.active end},
        LrDate={currentTime=function() w.clock=w.clock+1; return w.clock end},
        LrPathUtils={parent=function(p) return p:match('^(.*)/[^/]+$') end,
            leafName=function(p) return p:match('([^/]+)$') end,child=function(p,n) return p..'/'..n end,
            getStandardFilePath=function() return '/tmp' end},
        LrExportSession=function(args)
            local path=args.exportSettings.export_destinationPathPrefix..'/preview.jpg'
            return {doExportOnCurrentTask=function() w.disk[path]=jpeg end,renditions=function()
                local done=false
                return function()
                    if done then return end; done=true
                    return 1,{waitForRender=function() return true,path end}
                end
            end}
        end,
        LrFileUtils={exists=function(path)
                w:event('exists'); return w.disk[path]==true and 'directory' or w.disk[path] and 'file' or nil
            end,
            createAllDirectories=function(path) w.disk[path]=true end,
            delete=function(path)
                w.disk[path]=nil
                for key in pairs(w.disk) do if key:sub(1,#path+1)==path..'/' then w.disk[key]=nil end end
                return true
            end,
            move=function(src,dst)
                if w.failCommit and dst=='/photos/原片 a.xmp' then return false end
                if not w.disk[src] or w.disk[dst] then return false end
                w.disk[dst],w.disk[src]=w.disk[src],nil; return true
            end},
        LrMD5={computeMd5=function(xml)
            w.hashes[#w.hashes+1]=xml; w:event('md5')
            if w.badMd5~=nil then return w.badMd5 end
            return string.format('%032x',#w.hashes)
        end},
        LrHttp={post=function(url,body,headers,method,timeout,...)
            assert(select('#',...)==0,'no invented SDK options')
            w.calls[#w.calls+1]={url=url,body=body,headers=headers,method=method,timeout=timeout}
            w:event('http')
            return w.body,w.headers
        end},
    }
    w.sdk=sdk
    _G.import=function(name)
        if w.missingImport==name then error('SECRET missing namespace',0) end
        return assert(sdk[name],'unexpected SDK namespace '..name)
    end
    _G.MAC_ENV,_G.WIN_ENV=true,false
    for _,name in ipairs({'SidecarSync','Settings','Runtime','Apply','Sidecar'}) do package.loaded[name]=nil end
    w.sync=require 'SidecarSync'
    function w:snapshot()
        local settings=clone(self.settings)
        return {catalog=self.catalog,catalogPath=self.catalog:getPath(),photo=self.photo,path=self.path,
            fileFormat=self.format,settings=settings,current=Params.current(settings)}
    end
    function w:run(s,xml)
        local result
        local co=coroutine.create(function() result=self.sync.run(s or self:snapshot(),xml or self.xml) end)
        repeat
            local ok,err=coroutine.resume(co); assert(ok,err)
        until coroutine.status(co)=='dead'
        return result
    end
    function w:capture(isCancelled)
        local result
        local co=coroutine.create(function()
            local ok,s=self.sdk.LrTasks.pcall(function() return require('PhotoContext').capture(isCancelled) end)
            assert(ok,s); result=s
        end)
        repeat local ok,err=coroutine.resume(co); assert(ok,err) until coroutine.status(co)=='dead'
        return result
    end
    function w:apply(value,snapshot)
        local result
        local co=coroutine.create(function()
            result=require('Apply').run(snapshot or self:snapshot(),{analysis='测试',confidence='high',
                edits=Json.array(value==nil and {} or {{param='Highlights2012',value=value}})},false)
        end)
        repeat
            local ok,err=coroutine.resume(co); if not ok then return nil,err end
        until coroutine.status(co)=='dead'
        return result
    end
    function w:mockDisk()
        io.open=function(path,mode)
            if mode=='wb' then
                w.writes=w.writes+1
                if w.failPrepare then return nil end
                w.disk[path]=''
                return {write=function(_,s) w.disk[path]=s; return true end,close=function() return true end}
            end
            if w.disk[path]==nil then return nil end
            return {read=function(_,n) return n=='*a' and w.disk[path] or w.disk[path]:sub(1,n) end,
                close=function() return true end}
        end
        local Sidecar=require 'Sidecar'
        local discard=Sidecar.discard
        Sidecar.discard=function(tx) w.discards=w.discards+1; return discard(tx) end
    end
    return w
end
local function resultIs(result,status,flags,message)
    flags=flags or {}
    assert(type(result)=='table' and result.status==status and result.completed==false)
    for _,key in ipairs({'catalog_verified','sidecar_verified','dispatched'}) do
        assert(type(result[key])=='boolean' and result[key]==(flags[key]==true),key)
    end
    local keys={status=true,completed=true,catalog_verified=true,sidecar_verified=true,dispatched=true,message=true}
    local count=0; for key in pairs(result) do assert(keys[key],key); count=count+1 end
    assert(count==6,'exactly six result fields')
    assert(result.message==(message or (status=='parameters_verified' and VERIFIED
        or status=='unchanged' and '侧载无字节变化，未触发自动同步。' or MANUAL)))
    assert(not Json.encode(result):find('SECRET',1,true))
end
local tests=0
local function test(name,fn)
    local w=mock(); local ok,err=pcall(fn,w); io.open,Json.encode=realOpen,realEncode
    if not ok then error(name..': '..tostring(err),0) end
    tests=tests+1; print('PASS '..name)
end
local function assertRequest(w,index,path,port,expected)
    local call=assert(w.calls[index])
    assert(call.url=='http://127.0.0.1:'..(port or 8765)..'/sidecar/sync')
    assert(call.method=='POST' and call.timeout==65)
    local body=Json.decode(call.body); local count=0; for _ in pairs(body) do count=count+1 end
    assert(count==3 and body.path==path and body.sidecar_md5==(w.badMd5 or string.format('%032x',index)):lower())
    expected=expected or {catalog_id=w.catalog:getPath(),photo_id=tostring(w.photo.localIdentifier),settings=w.settings}
    assert(Json.encode(body.expected_context)==Json.encode(expected),'exact full expected context')
    assert(#call.body<=65536 and not Json.isArray(body.expected_context.settings))
    assert(Json.encode(call.headers)==Json.encode({{field='Content-Type',value='application/json'},
        {field='X-Palantir-Client',value='lightroom'}}))
end

test('real default settings enable sync with local-only config and no credentials',function(w)
    local config=require('Settings').get()
    assert(config.autoReread==true and config.localPort==8765 and config.bridgeEnabled==true and config.apiKey==nil)
    resultIs(w:run(),'parameters_verified',success())
    assert(#w.calls==1 and #w.hashes==1 and w.hashes[1]==w.xml)
    assertRequest(w,1,w.path)
end)
for _,mode in ipairs({false,true}) do
    test('disabled config skips MD5, context and HTTP with localMode='..tostring(mode),function(w)
        w.prefs.localMode,w.prefs.autoReread=mode,false
        w.throwAt='md5'; w.target=nil
        resultIs(w:run(),'disabled')
        assert(#w.calls==0 and #w.hashes==0 and #w.events==1 and w.events[1]=='prefs')
    end)
    test('enabled sync uses configured loopback port with localMode='..tostring(mode),function(w)
        w.prefs.localMode,w.prefs.autoReread,w.prefs.localPort=mode,true,9988
        w.prefs.apiKey='SECRET key'; w.prefs.baseUrl='https://SECRET.invalid'
        resultIs(w:run(),'parameters_verified',success()); assertRequest(w,1,w.path,9988)
        assert(not w.calls[1].body:find('SECRET',1,true))
    end)
end
test('uppercase CR3 path and bytes are passed unchanged',function(w)
    w.path='/photos/另一张.CR3'; w.disk[w.path]='RAW'
    local xml=w.xml..'\r\n<!-- exact bytes -->'
    resultIs(w:run(nil,xml),'parameters_verified',success())
    assert(w.hashes[1]==xml); assertRequest(w,1,w.path)
end)
for _,port in ipairs({'8765','8765/evil','',false,0,-1,65536,1.5,0/0,math.huge}) do
    test('invalid port fails closed without HTTP: '..tostring(port),function(w)
        w.prefs.localPort=port
        assert(require('Settings').get().localPort==port or port~=port)
        resultIs(w:run(),'manual_sync_required'); assert(#w.calls==0 and #w.hashes==0)
    end)
end
for _,event in ipairs({'prefs','md5','catalog','target','targets','raw:path','raw:isVirtualCopy','raw:fileFormat','exists','settings','http'}) do
    test('SDK exception is fixed manual result with no retry: '..event,function(w)
        w.throwAt=event
        resultIs(w:run(),'manual_sync_required',nil,event=='http' and UNKNOWN or MANUAL)
        assert(#w.calls==(event=='http' and 1 or 0))
    end)
end
for _,name in ipairs({'LrMD5','LrHttp','LrApplication','LrFileUtils'}) do
    test('missing SDK namespace is manual without dispatch: '..name,function(w)
        w.missingImport=name; resultIs(w:run(),'manual_sync_required'); assert(#w.calls==0)
    end)
end
for _,event in ipairs({'prefs','settings','http'}) do
    test('yielding SDK call remains protected without native pcall: '..event,function(w)
        w.yieldAt=event; resultIs(w:run(),'parameters_verified',success()); assert(#w.calls==1)
    end)
end
for _,value in ipairs({false,'bad',string.rep('z',32),string.rep('a',31)}) do
    test('invalid MD5 result never reaches HTTP: '..tostring(value),function(w)
        w.badMd5=value; resultIs(w:run(),'manual_sync_required'); assert(#w.calls==0)
    end)
end
local gates={
    windows=function(w) WIN_ENV=true; MAC_ENV=false end,
    unknown_platform=function(w) MAC_ENV=nil end,
    jpeg=function(w) w.path='/photos/a.jpg' end,
    dng=function(w) w.path='/photos/a.dng' end,
    relative_path=function(w) w.path='photos/a.nef' end,
    control_path=function(w) w.path='/photos/a\n.nef' end,
    virtual=function(w) w.virtual=true end,
    format=function(w) w.format='JPEG' end,
    missing_original=function(w) w.disk[w.path]=nil end,
    catalog=function(w) w.active={getPath=function() return '/other.lrcat' end} end,
    catalog_path=function(w) w.catalog.getPath=function() return '/other.lrcat' end end,
    primary=function(w) w.target={localIdentifier=11} end,
    no_primary=function(w) w.target=nil end,
    path_drift=function(w) w.path='/photos/b.nef' end,
    settings_drift=function(w) w.settings.Highlights2012=-9 end,
    nested_drift=function(w) w.settings.Nested.masks.amount=99 end,
}
for name,change in pairs(gates) do
    test('preflight prevents dispatch: '..name,function(w)
        local s=w:snapshot(); change(w)
        if name=='jpeg' or name=='dng' or name=='relative_path' or name=='control_path' then s.path=w.path end
        resultIs(w:run(s),'manual_sync_required'); assert(#w.calls==0)
    end)
end
test('same-id wrapper is read again rather than trusting stale primary settings',function(w)
    local s=w:snapshot()
    w.target={localIdentifier=10,getRawMetadata=w.photo.getRawMetadata,
        getDevelopSettings=function() local t=clone(w.settings); t.Highlights2012=-5; return t end}
    resultIs(w:run(s),'manual_sync_required'); assert(#w.calls==0)
end)
test('selection changes during yielding metadata reads block dispatch',function(w)
    w.hook=function(name) if name=='raw:isVirtualCopy' then w.target={localIdentifier=11} end end
    resultIs(w:run(),'manual_sync_required'); assert(#w.calls==0)
end)
test('uppercase MD5 is normalized without changing committed bytes or path',function(w)
    w.badMd5='ABCDEF0123456789ABCDEF0123456789'
    resultIs(w:run(),'parameters_verified',success()); assertRequest(w,1,w.path)
end)
test('older snapshot without catalogPath binds through catalog getPath only',function(w)
    local s=w:snapshot(); s.catalogPath=nil
    resultIs(w:run(s),'parameters_verified',success()); assertRequest(w,1,w.path)
    assert(s.catalogPath==nil,'do not mutate legacy analysis snapshot')
end)
local missingIdentity={
    no_local_identifier=function(w,s) w.photo.localIdentifier=nil end,
    empty_local_identifier=function(w,s) w.photo.localIdentifier='' end,
    boolean_local_identifier=function(w,s) w.photo.localIdentifier=false end,
    table_local_identifier=function(w,s) w.photo.localIdentifier={} end,
    nonfinite_local_identifier=function(w,s) w.photo.localIdentifier=0/0 end,
    no_catalog_identity=function(w,s) s.catalogPath=nil; w.catalog.getPath=nil end,
    no_catalog_getPath=function(w,s) w.catalog.getPath=nil end,
    empty_catalog_identity=function(w,s) s.catalogPath='' end,
    invalid_catalog_identity=function(w,s) s.catalogPath=42 end,
    empty_catalog_path=function(w,s) s.catalogPath=nil; w.catalog.getPath=function() return '' end end,
    no_settings=function(w,s) s.settings=nil end,
    array_settings=function(w,s) s.settings=Json.array() end,
    null_settings=function(w,s) s.settings=Json.null end,
}
for name,change in pairs(missingIdentity) do
    test('unbound legacy or invalid context is manual without guessed identity: '..name,function(w)
        local s=w:snapshot(); change(w,s)
        resultIs(w:run(s),'manual_sync_required'); assert(#w.calls==0)
    end)
end
test('nil primary uses the sole getTargetPhotos photo without changing selection',function(w)
    w.selected={w.photo}; w.target=nil
    resultIs(w:run(),'parameters_verified',success()); assertRequest(w,1,w.path)
    assert(w.target==nil and w.selected[1]==w.photo)
end)
for _,primary in ipairs({true,false}) do
    test('multi-selection is not a valid notification with primary='..tostring(primary),function(w)
        w.selected={w.photo,{localIdentifier=11}}; if not primary then w.target=nil end
        resultIs(w:run(),'manual_sync_required'); assert(#w.calls==0)
    end)
    test('real Apply never stages or writes for multi-selection with primary='..tostring(primary),function(w)
        w:mockDisk(); w.selected={w.photo,{localIdentifier=11}}; if not primary then w.target=nil end
        local result,err=w:apply(-20)
        assert(not result and err and w.writes==0 and w.applies==0 and #w.calls==0)
    end)
end
test('real Apply supports unique nil-primary fallback through the HTTP hook',function(w)
    w:mockDisk(); w.selected={w.photo}; w.target=nil
    local result,err=w:apply(-20); assert(result,err)
    resultIs(result.sync,'parameters_verified',success()); assertRequest(w,1,w.path)
    assert(w.applies==1 and w.target==nil)
end)
test('nested SDK arrays objects booleans and future fields match the real bridge encoding',function(w)
    w.settings.Nested={masks={{amount=7,points={{0,1},{2,3}}}},emptyObject={},
        emptyArray=Json.array(),nullValue=Json.null,flag=false,number=1,text='1'}
    w.photo.catalog=w.catalog
    w.sdk.LrTasks.canYield=function() return true end
    w.sdk.LrTasks.sleep=function() w:event('bridge:sleep') end
    local bridge=require('BridgeCommands').new({instanceId='instance-test',alive=function() return true end})
    local observed
    local co=coroutine.create(function()
        observed=bridge:execute({protocol=1,server_epoch='epoch-test',instance_id='instance-test',
            request_id='request-test',action='sidecar_snapshot',path=w.path})
    end)
    repeat local ok,err=coroutine.resume(co); assert(ok,err) until coroutine.status(co)=='dead'
    assert(observed.ok,observed.code)
    resultIs(w:run(),'parameters_verified',success()); assertRequest(w,1,w.path)
    local settings=Json.decode(w.calls[1].body).expected_context.settings
    assert(Json.encode(settings)==Json.encode(observed.photos[1].settings))
    assert(Json.isArray(settings.Nested.masks) and Json.isArray(settings.Nested.masks[1].points[1]))
    assert(Json.isArray(settings.Nested.emptyArray) and not Json.isArray(settings.Nested.emptyObject))
    assert(settings.Nested.nullValue==Json.null and settings.Nested.flag==false)
    assert(settings.FutureSDKSetting=='preserved' and settings.Nested.number~=settings.Nested.text)
end)
for _,change in ipairs({'array_to_object','null_to_object','boolean_to_number','number_to_string'}) do
    test('strict preflight preserves JSON structural differences: '..change,function(w)
        w.settings.Typed={array=Json.array(),null=Json.null,boolean=true,number=1}
        local s=w:snapshot()
        if change=='array_to_object' then w.settings.Typed.array={}
        elseif change=='null_to_object' then w.settings.Typed.null={}
        elseif change=='boolean_to_number' then w.settings.Typed.boolean=1
        else w.settings.Typed.number='1' end
        resultIs(w:run(s),'manual_sync_required'); assert(#w.calls==0)
    end)
end
test('old full settings are never replaced by first observed changed catalog settings',function(w)
    local s=w:snapshot(); w.settings.Highlights2012=-20; w.settings.Nested.curves[1][2]=99
    local after=require('PhotoContext').afterApply(s,{Highlights2012=-20})
    resultIs(w:run(after),'manual_sync_required'); assert(#w.calls==0)
    assert(after.settings.Nested.curves[1][2]==0 and s.settings.Highlights2012==0)
end)
for _,field in ipairs({'settings','catalog','photo'}) do
    test('notification carries original expectation across HTTP handoff drift: '..field,function(w)
        local s=w:snapshot()
        local expected={catalog_id=s.catalogPath,photo_id=tostring(s.photo.localIdentifier),settings=clone(s.settings)}
        w.hook=function(name)
            if name=='http' then
                if field=='settings' then w.settings.Nested.curves[1][2]=99
                elseif field=='catalog' then w.catalog.getPath=function() return '/catalog/other.lrcat' end
                else w.photo.localIdentifier=99 end
                -- Model Python's strict first-observation contract, not a server test.
                local sent=Json.decode(w.calls[1].body).expected_context
                local observed={catalog_id=w.catalog:getPath(),photo_id=tostring(w.photo.localIdentifier),settings=w.settings}
                assert(Json.encode(sent)==Json.encode(expected) and Json.encode(sent)~=Json.encode(observed))
                w.body=Json.encode({status='manual_sync_required',completed=false,dispatched=false,
                    catalog_verified=false,sidecar_verified=false})
            end
        end
        resultIs(w:run(s),'manual_sync_required'); assert(#w.calls==1)
        assertRequest(w,1,s.path,nil,expected)
    end)
end
for _,event in ipairs({'md5','raw:isVirtualCopy','raw:fileFormat'}) do
    test('capture weak-key cancellation survives packaging and preflight at '..event,function(w)
        w:mockDisk(); local cancelled=false
        local s=w:capture(function() return cancelled end)
        local after=require('PhotoContext').afterApply(s,{})
        w.hook=function(name) if name==event then cancelled=true end end
        resultIs(w:run(after),'manual_sync_required'); assert(#w.calls==0)
    end)
end
test('cancellation at final yielding selection check is the last check before post',function(w)
    w:mockDisk(); local cancelled=false
    local s=w:capture(function() return cancelled end)
    local settingsReads=0
    w.hook=function(name)
        if name=='settings' then settingsReads=settingsReads+1 end
        if name=='targets' and settingsReads==2 then cancelled=true end
    end
    w.yieldAt='targets'
    resultIs(w:run(s),'manual_sync_required'); assert(#w.calls==0 and settingsReads==2)
end)
test('cancellation during JSON packaging blocks HTTP',function(w)
    w:mockDisk(); local cancelled=false
    local s=w:capture(function() return cancelled end)
    Json.encode=function(value)
        local body=realEncode(value)
        if type(value)=='table' and value.expected_context then cancelled=true end
        return body
    end
    resultIs(w:run(s),'manual_sync_required'); assert(#w.calls==0)
end)
test('final settings read from a replacement wrapper keeps capture cancellation',function(w)
    w:mockDisk(); local cancelled=false
    local s=w:capture(function() return cancelled end)
    local reads=0
    w.target={localIdentifier=10,getRawMetadata=w.photo.getRawMetadata,getDevelopSettings=function()
        reads=reads+1; if reads==2 then cancelled=true end
        return clone(w.settings)
    end}
    resultIs(w:run(s),'manual_sync_required'); assert(reads==2 and #w.calls==0)
end)
test('catalog path drift during legacy identity binding cannot be accepted',function(w)
    local s=w:snapshot(); s.catalogPath=nil
    local calls=0
    w.catalog.getPath=function()
        calls=calls+1; return calls==1 and '/catalog/main.lrcat' or '/catalog/other.lrcat'
    end
    resultIs(w:run(s),'manual_sync_required'); assert(#w.calls==0 and calls>=2)
end)
for _,event in ipairs({'raw:isVirtualCopy','raw:fileFormat'}) do
    test('post-encoding catalog mutation during preflight remains manual at '..event,function(w)
        w.hook=function(name) if name==event then w.settings.FutureSDKSetting='changed' end end
        resultIs(w:run(),'manual_sync_required'); assert(#w.calls==0)
    end)
end
test('committed Apply never promotes unrelated readback changes into its expectation',function(w)
    w:mockDisk(); local s=w:snapshot()
    w.hook=function(name)
        if name=='settings' and w.applies==1 then w.settings.Nested.curves[1][2]=99 end
    end
    local result,err=w:apply(-20,s); assert(result,err)
    resultIs(result.sync,'manual_sync_required')
    assert(w.applies==1 and #w.calls==0 and s.settings.Nested.curves[1][2]==0)
    assert(w.disk[result.backup]==w.xml and Xmp.parse(w.disk[result.path]).Highlights2012==-20)
end)
for _,missing in ipairs({'localIdentifier','catalogPath'}) do
    test('legacy Apply commits normally but missing '..missing..' requires manual sync',function(w)
        w:mockDisk(); local s=w:snapshot()
        if missing=='localIdentifier' then w.photo.localIdentifier=nil
        else s.catalogPath=nil; w.catalog.getPath=nil end
        local result,err=w:apply(-20,s); assert(result,err)
        resultIs(result.sync,'manual_sync_required')
        assert(w.applies==1 and #w.calls==0 and w.disk[result.backup]==w.xml)
        assert(Xmp.parse(w.disk[result.path]).Highlights2012==-20)
    end)
end
test('committed Apply cancelled during signing is manual and never reapplies',function(w)
    w:mockDisk(); local cancelled=false
    local s=w:capture(function() return cancelled end)
    w.hook=function(name) if name=='md5' then cancelled=true end end
    local before=w.disk['/photos/原片 a.xmp']
    local result,err=w:apply(-20,s); assert(result,err)
    resultIs(result.sync,'manual_sync_required')
    assert(w.applies==1 and w.discards==1 and #w.calls==0 and w.disk[result.backup]==before)
    assert(Xmp.parse(w.disk[result.path]).Highlights2012==-20)
end)
test('full UTF-8 HTTP body at exactly 64 KiB is sent once without truncation',function(w)
    w.settings.Payload=''
    local initial=Json.encode({path=w.path,sidecar_md5=string.rep('0',32),expected_context={
        catalog_id=w.catalog:getPath(),photo_id=tostring(w.photo.localIdentifier),settings=w.settings}})
    local remaining=65536-#initial
    w.settings.Payload=string.rep('照',math.floor(remaining/3))..string.rep('x',remaining%3)
    resultIs(w:run(),'parameters_verified',success())
    assert(#w.calls[1].body==65536); assertRequest(w,1,w.path)
    w.settings.Payload=w.settings.Payload..'x'
    resultIs(w:run(),'manual_sync_required',nil,TOO_LARGE); assert(#w.calls==1)
end)
test('large full settings fail explicitly after real Apply without truncation or replay',function(w)
    w:mockDisk(); w.settings.LargeMask=string.rep('x',65536)
    local result,err=w:apply(-20); assert(result,err)
    resultIs(result.sync,'manual_sync_required',nil,TOO_LARGE)
    assert(w.applies==1 and #w.calls==0 and #w.settings.LargeMask==65536)
    assert(w.disk[result.backup]==w.xml and Xmp.parse(w.disk[result.path]).Highlights2012==-20)
end)
local invalidResponses={
    {name='nil body'}, {name='non-string',body={}}, {name='empty',body=''},
    {name='invalid JSON',body='{SECRET'}, {name='array',body='[]'}, {name='null',body='null'},
    {name='primitive',body='true'}, {name='empty object',body='{}'},
    {name='duplicate key',body='{"status":"parameters_verified","status":"SECRET"}'},
    {name='oversize',body=string.rep(' ',65537)},
    {name='unknown status',body='{"status":"SECRET","completed":true}'},
    {name='unknown completed menu',body='{"status":"completed","completed":true,"catalog_verified":true,"sidecar_verified":true,"dispatched":true}'},
    {name='menu only',body='{"status":"menu_dispatched","completed":true,"dispatched":true}'},
    {name='file only',body='{"status":"sidecar_written","completed":true,"sidecar_verified":true}'},
    {name='unknown code',body='{"error":{"code":"SECRET","message":"SECRET"}}'},
}
for _,case in ipairs(invalidResponses) do
    test('malformed response becomes manual: '..case.name,function(w)
        w.body=case.body; resultIs(w:run(),'manual_sync_required',nil,UNKNOWN); assert(#w.calls==1)
    end)
end
for _,key in ipairs({'status','catalog_verified','sidecar_verified','dispatched'}) do
    for _,bad in ipairs({false,'true',1,Json.null}) do
        test('strict success schema rejects '..key..'='..tostring(bad),function(w)
            local value=success(); value[key]=bad; w.body=Json.encode(value)
            local result=w:run(); assert(result.status=='manual_sync_required' and result.completed==false)
            assert(result.message==UNKNOWN and #w.calls==1)
        end)
    end
    test('strict success schema requires '..key,function(w)
        local value=success(); value[key]=nil; w.body=Json.encode(value)
        local result=w:run(); resultIs(result,'manual_sync_required',nil,UNKNOWN); assert(#w.calls==1)
    end)
end
for _,status in ipairs({201,204,301,400,403,404,409,500,'0200',false}) do
    test('non-200 rejects even otherwise successful body: '..tostring(status),function(w)
        w.headers={status=status}; resultIs(w:run(),'manual_sync_required',nil,UNKNOWN); assert(#w.calls==1)
    end)
end
for _,code in ipairs({'timedOut',-1001,'cannotConnectToHost','SECRET unknown error'}) do
    test('transport error never trusts apparent HTTP success: '..tostring(code),function(w)
        w.headers={status=200,error={errorCode=code,message='SECRET'}}
        resultIs(w:run(),'manual_sync_required',nil,UNKNOWN); assert(#w.calls==1)
    end)
end
test('missing headers and missing status never count as verified',function(w)
    w.headers=nil; resultIs(w:run(),'manual_sync_required',nil,UNKNOWN)
    w.headers={}; resultIs(w:run(),'manual_sync_required',nil,UNKNOWN); assert(#w.calls==2)
end)
test('string 200 and null error are allowed; reason/timing ignored and completed always false',function(w)
    w.headers={status='200',error=Json.null}
    local value=success(); value.completed=true; w.body=Json.encode(value)
    resultIs(w:run(),'parameters_verified',success()); assert(#w.calls==1)
end)
test('success with error or unknown code never verifies',function(w)
    local value=success(); value.code='SECRET'; w.body=Json.encode(value)
    resultIs(w:run(),'manual_sync_required',nil,UNKNOWN)
    value.code=nil; value.error={message='SECRET'}; w.body=Json.encode(value)
    resultIs(w:run(),'manual_sync_required',nil,UNKNOWN); assert(#w.calls==2)
end)
test('manual result retains only explicit boolean evidence, not arbitrary reason or completion',function(w)
    local value=success(); value.status='manual_sync_required'; value.catalog_verified=false; value.completed=true
    w.body=Json.encode(value); resultIs(w:run(),'manual_sync_required',value); assert(#w.calls==1)
end)
for _,reason in ipairs({'not_running','menu_unavailable'}) do
    test('known menu blocker keeps ordinary manual guidance: '..reason,function(w)
        w.body=Json.encode(manual(reason,'blocked'))
        local result=w:run(); resultIs(result,'manual_sync_required')
        assert(result.dispatched==false and #w.calls==1)
    end)
end
for _,outcome in ipairs({'unknown','unknown_outcome'}) do
    for _,dispatched in ipairs({false,true}) do
        test('uncertain dispatch never equates false with unexecuted: '..outcome..' '..tostring(dispatched),function(w)
            local value=manual('unconfirmed_channel_result',outcome)
            value.dispatched=dispatched; value.dispatch_attempted=true
            value.observations={{metadata_status='SECRET'}}; w.body=Json.encode(value)
            local result=w:run(); resultIs(result,'manual_sync_required',value,UNKNOWN)
            assert(#w.calls==1 and result.message:find('先核对',1,true)<result.message:find('手动',1,true))
            assert(not result.message:find('请手动执行',1,true))
            for _=1,3 do
                result=w.sync.result(result.status,result)
                resultIs(result,'manual_sync_required',value,UNKNOWN)
            end
        end)
    end
    test('unknown dispatch takes precedence over a known blocker or protection: '..outcome,function(w)
        for _,reason in ipairs({'not_running','protected_photo'}) do
            w.body=Json.encode(manual(reason,outcome))
            resultIs(w:run(),'manual_sync_required',nil,UNKNOWN)
        end
        assert(#w.calls==2)
    end)
end
local protectionReasons={'protected_photo','unverifiable_reload_scope',
    'catalog_sidecar_conflict_outside_write','expected_context_changed'}
for _,reason in ipairs(protectionReasons) do
    test('known protection pauses without instructing unconditional reload: '..reason,function(w)
        local value=manual(reason); value.sidecar_verified=true
        value.message='SECRET 请手动执行重读'; w.body=Json.encode(value)
        local result=w:run(); resultIs(result,'manual_sync_required',value,PROTECTED)
        assert(result.message:find('先核对',1,true)<result.message:find('手动',1,true))
        assert(not result.message:find('请手动执行',1,true) and #w.calls==1)
        for _=1,3 do
            result=w.sync.result(result.status,result)
            resultIs(result,'manual_sync_required',value,PROTECTED)
        end
    end)
end
for _,httpStatus in ipairs({200,'200'}) do
    test('valid HTTP disabled is normalized to disabled: '..type(httpStatus),function(w)
        local value=manual('auto_reread_disabled'); value.status='disabled'
        w.headers={status=httpStatus}; w.body=Json.encode(value)
        local result=w:run(); resultIs(result,'disabled')
        resultIs(w.sync.result(result.status,result),'disabled'); assert(#w.calls==1)
        w.body='{"status":"disabled","message":"SECRET"}'
        resultIs(w:run(),'disabled'); assert(#w.calls==2)
    end)
end
for _,status in ipairs({'parameters_verified','disabled'}) do
    test('uncertain dispatch overrides apparent '..status,function(w)
        local value=status=='parameters_verified' and success() or manual('auto_reread_disabled')
        value.status=status; value.dispatch_outcome='unknown_outcome'; w.body=Json.encode(value)
        resultIs(w:run(),'manual_sync_required',value,UNKNOWN); assert(#w.calls==1)
    end)
end
for _,message in ipairs({UNKNOWN,PROTECTED,TOO_LARGE,VERIFIED,'SECRET forged completion'}) do
    test('HTTP message cannot impersonate a local diagnostic: '..message,function(w)
        local value=manual('not_running','blocked'); value.message=message
        w.body=Json.encode(value); resultIs(w:run(),'manual_sync_required')
        value=success(); value.message=message
        w.body=Json.encode(value); resultIs(w:run(),'parameters_verified',success())
        assert(#w.calls==2)
    end)
end
for _,reason in ipairs({'SECRET','protected_photo_suffix','prefix_expected_context_changed','PROTECTED_PHOTO'}) do
    test('only exact protection reasons change guidance: '..reason,function(w)
        local value=manual(reason); value.message=PROTECTED
        w.body=Json.encode(value); resultIs(w:run(),'manual_sync_required'); assert(#w.calls==1)
    end)
end
for _,failure in ipairs({'non200','transport','error','code','status','invalid_flag','array'}) do
    test('forged protection response cannot downgrade unknown outcome: '..failure,function(w)
        local value=manual('protected_photo'); value.message=PROTECTED
        if failure=='non200' then w.headers={status=503}
        elseif failure=='transport' then w.headers={status=200,error='SECRET'}
        elseif failure=='error' then value.error={message='SECRET'}
        elseif failure=='code' then value.code='protected_photo'
        elseif failure=='status' then value.status='completed'
        elseif failure=='invalid_flag' then value.dispatched='false'
        else value=Json.array({value}) end
        w.body=Json.encode(value); resultIs(w:run(),'manual_sync_required',nil,UNKNOWN)
        assert(#w.calls==1)
    end)
end
for _,status in ipairs({'manual_sync_required','disabled'}) do
    for _,key in ipairs({'catalog_verified','sidecar_verified','dispatched','completed','reason','dispatch_outcome'}) do
        test('malformed '..status..' field is unknown: '..key,function(w)
            local value=manual('not_running'); value.status=status; value[key]=Json.null
            w.body=Json.encode(value); resultIs(w:run(),'manual_sync_required',nil,UNKNOWN)
            assert(#w.calls==1)
        end)
    end
end
for _,key in ipairs({'catalog_verified','sidecar_verified','dispatched'}) do
    test('disabled with contradictory positive evidence is not trusted: '..key,function(w)
        local value=manual('auto_reread_disabled'); value.status='disabled'; value[key]=true
        w.body=Json.encode(value); resultIs(w:run(),'manual_sync_required',nil,UNKNOWN)
        assert(#w.calls==1)
    end)
end
test('post exception stays unknown even when the SDK yields after handoff',function(w)
    w.sdk.LrHttp.post=function()
        w.calls[#w.calls+1]={}; coroutine.yield('sent'); error('SECRET post failure',0)
    end
    resultIs(w:run(),'manual_sync_required',nil,UNKNOWN); assert(#w.calls==1)
end)
test('attempt tracking is local to one request and is not leaked to later preflight failures',function(w)
    w.throwAt='http'; resultIs(w:run(),'manual_sync_required',nil,UNKNOWN)
    w.throwAt='md5'; resultIs(w:run(),'manual_sync_required'); assert(#w.calls==1)
    w.throwAt=nil; w.body=Json.encode(manual('menu_unavailable','blocked'))
    resultIs(w:run(),'manual_sync_required'); assert(#w.calls==2)
end)
test('result normalization retains only exact local strings and explicit booleans',function(w)
    for _,message in ipairs({UNKNOWN,PROTECTED,TOO_LARGE}) do
        local value=w.sync.result('manual_sync_required',{message=message,dispatched=true})
        for _=1,3 do
            local nextValue=w.sync.result(value.status,value)
            resultIs(nextValue,'manual_sync_required',{dispatched=true},message)
            assert(nextValue~=value); value=nextValue
        end
        resultIs(w.sync.result('manual_sync_required',{message=message..'SECRET'}),'manual_sync_required')
    end
    local fake=setmetatable({status='manual_sync_required'},{__index={message=UNKNOWN,dispatched=true}})
    resultIs(w.sync.result(fake.status,fake),'manual_sync_required')
end)
for _,reason in ipairs(protectionReasons) do
    test('real Apply preserves protection diagnosis after sanitization: '..reason,function(w)
        w:mockDisk(); w.body=Json.encode(manual(reason))
        local result,err=w:apply(-20); assert(result,err)
        resultIs(result.sync,'manual_sync_required',nil,PROTECTED)
        resultIs(w.sync.result(result.sync.status,result.sync),'manual_sync_required',nil,PROTECTED)
        assert(w.applies==1 and #w.calls==1 and w.disk[result.backup]==w.xml)
        assert(Xmp.parse(w.disk[result.path]).Highlights2012==-20)
    end)
end
for _,outcome in ipairs({'unknown','unknown_outcome'}) do
    test('real Apply retains unknown diagnosis with unconfirmed dispatch: '..outcome,function(w)
        w:mockDisk(); w.body=Json.encode(manual('dispatch_unconfirmed',outcome))
        local result,err=w:apply(-20); assert(result,err)
        resultIs(result.sync,'manual_sync_required',nil,UNKNOWN)
        assert(w.applies==1 and #w.calls==1 and w.disk[result.backup]==w.xml)
    end)
end
test('real Apply accepts server disabled without turning it into failure or retry',function(w)
    w:mockDisk(); local value=manual('auto_reread_disabled'); value.status='disabled'; w.body=Json.encode(value)
    local result,err=w:apply(-20); assert(result,err)
    resultIs(result.sync,'disabled')
    assert(w.applies==1 and #w.calls==1 and w.disk[result.backup]==w.xml)
end)
test('five consecutive standalone calls do not cache results or retry',function(w)
    for i=1,5 do
        local xml=w.xml..'<!--'..i..'-->'
        resultIs(w:run(nil,xml),'parameters_verified',success())
        assert(#w.calls==i and #w.hashes==i and w.hashes[i]==xml)
        assertRequest(w,i,w.path)
    end
end)
test('real Apply skips HTTP for zero edits and byte-identical committed sidecar',function(w)
    w:mockDisk()
    local result=assert(w:apply(nil)); resultIs(result.sync,'unchanged')
    assert(w.applies==0 and w.writes==0 and #w.calls==0 and #w.hashes==0)
    w.disk['/photos/原片 a.xmp']=Xmp.merge(w.xml,{{param='Highlights2012',value=-20}})
    result=assert(w:apply(-20)); resultIs(result.sync,'unchanged')
    assert(w.applies==1 and result.count==1 and #w.calls==0 and #w.hashes==0)
    assert(w.disk[result.backup]==w.disk[result.path])
end)
for _,failure in ipairs({'failPrepare','failApply','failCommit'}) do
    test('real Apply failure never calls HTTP: '..failure,function(w)
        w:mockDisk(); w[failure]=true
        local result,err=w:apply(-20); assert(result==nil and err)
        assert(#w.calls==0 and #w.hashes==0)
    end)
end
test('five real commits hash exact bytes after discard with one HTTP each and unchanged backups/count',function(w)
    w:mockDisk(); w.yieldAt='http'
    w.hook=function(name)
        if name=='md5' or name=='http' then
            assert(w.discards==w.applies,'discard must run before hashing or HTTP')
            for path in pairs(w.disk) do assert(not path:find('.tmp',1,true),'temporary file leaked') end
        end
    end
    for i=1,5 do
        local before=w.disk['/photos/原片 a.xmp']
        local result,err=w:apply(-20-i); assert(result,err)
        resultIs(result.sync,'parameters_verified',success())
        assert(result.count==1 and w.applies==i and #w.calls==i and #w.hashes==i)
        assert(w.hashes[i]==w.disk[result.path] and w.disk[result.backup]==before)
        assertRequest(w,i,w.path)
    end
end)
test('five different RAW photos commit once each with independently bound full expectations',function(w)
    w:mockDisk(); local requests={}
    local template=w.photo
    for i=1,5 do
        w.path='/photos/consecutive-'..i..(i%2==0 and '.CR3' or '.NEF')
        local sidecar=w.path:gsub('%.[^.]+$','.xmp')
        w.photo={localIdentifier=100+i,getRawMetadata=template.getRawMetadata,
            getDevelopSettings=template.getDevelopSettings,applyDevelopSettings=template.applyDevelopSettings}
        w.target=w.photo; w.settings.Nested.masks.amount=i; w.settings.Highlights2012=0
        w.disk[w.path]='RAW '..i; w.disk[sidecar]=w.xml
        local s=w:snapshot()
        local result,err=w:apply(-20-i,s); assert(result,err)
        resultIs(result.sync,'parameters_verified',success()); assertRequest(w,i,w.path)
        assert(w.applies==i and w.discards==i and #w.calls==i and #w.hashes==i)
        assert(w.hashes[i]==w.disk[sidecar] and w.disk[result.backup]==w.xml)
        assert(s.settings.Highlights2012==0 and result.count==1)
        requests[i]={path=w.path,context={catalog_id=s.catalogPath,photo_id=tostring(w.photo.localIdentifier),
            settings=clone(w.settings)}}
    end
    for i,request in ipairs(requests) do assertRequest(w,i,request.path,nil,request.context) end
end)
for _,failure in ipairs({'timeout','exception','malformed','disabled'}) do
    test('real committed Apply remains successful and never reapplies after sync '..failure,function(w)
        w:mockDisk()
        if failure=='timeout' then w.headers={error={errorCode='timedOut'}}
        elseif failure=='exception' then w.throwAt='http'
        elseif failure=='malformed' then w.body='SECRET'
        else w.prefs.autoReread=false end
        local before=w.disk['/photos/原片 a.xmp']
        local result,err=w:apply(-20); assert(result,err)
        resultIs(result.sync,failure=='disabled' and 'disabled' or 'manual_sync_required',nil,
            failure=='disabled' and MANUAL or UNKNOWN)
        assert(w.applies==1 and result.count==1 and w.disk[result.backup]==before)
        assert(Xmp.parse(w.disk[result.path]).Highlights2012==-20)
        assert(#w.calls==(failure=='disabled' and 0 or 1))
    end)
end
print('Sidecar sync contracts: '..tests..' tests passed')
