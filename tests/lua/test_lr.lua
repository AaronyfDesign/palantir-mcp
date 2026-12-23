-- Contract tests against a deliberately small SDK mock. Not a substitute for LR.
local root=(arg[0]:match('^(.*[/\\])') or './')..'../../'
package.path=root..'plugins/LRDevelopAgent.lrplugin/?.lua;'..package.path
local f=assert(io.open(root..'tests/fixtures/preset-1.xmp','rb'))
local fixture=f:read('*a'); f:close()
local realOpen,realRename=io.open,os.rename
local Json=require 'Json'
local Params=require 'Params'
local Base64,Jpeg=require 'Base64',require 'Jpeg'
local realEncode=Base64.encode
local function clone(t) local o={}; for k,v in pairs(t) do o[k]=type(v)=='table' and clone(v) or v end; return o end
local state, disk, directories, time, callback, exportCount, createCount, moves, writes
local deniedWrite, failedMove, writeStatus, rejectApply, concurrent, target, active, licenseFailures, selected
local syncCalls, syncHook, applyCalls, deniedDelete, applyHook
local callbacks, requestHandles, thumbnailHook, sleepHook, exportHook, exportFailure, renderBytes
local renderCount, encodeCount, encodedBytes, previewReads, previewCloses
local Sync
local originalDiscard
local LrPhoto, catalog, sdk={},{},{}
local function reset()
    state={path='/photos/a.nef', fileFormat='RAW', isVirtualCopy=false,
        settings={Highlights2012=0,Sharpness=25,Exposure2012=0,Temperature=5500,Tint=10,
            WhiteBalance='Custom',ProcessVersion='15.4',Nested={1,2}}}
    disk={['/photos/a.nef']='original image',['/photos/a.xmp']=fixture}
    directories={['/photos']=true,['/tmp']=true}
    time,exportCount,createCount,moves,writes=0,0,0,0,0
    deniedWrite,failedMove,writeStatus,rejectApply,concurrent=nil,nil,'executed',false,false
    licenseFailures=nil
    syncCalls, syncHook, applyCalls, deniedDelete, applyHook=0,nil,0,nil,nil
    if originalDiscard then package.loaded.Sidecar.discard=originalDiscard end
    target,active,selected=LrPhoto,catalog,nil
    catalog.getPath=function() return '/catalog/main.lrcat' end
    LrPhoto.localIdentifier=10
    callback='immediate'
    callbacks,requestHandles={},setmetatable({},{__mode='v'})
    thumbnailHook,sleepHook,exportHook,exportFailure,renderBytes=nil,nil,nil,nil,nil
    renderCount,encodeCount,encodedBytes,previewReads,previewCloses=0,0,nil,0,0
end
local function segment(marker,data) local n=#data+2; return string.char(255,marker,math.floor(n/256),n%256)..data end
local function jpeg(w,h)
    return '\255\216'..segment(0xE1,'private GPS')..segment(0xC0,string.char(8,math.floor(h/256),h%256,math.floor(w/256),w%256,1,1,17,0))..'\255\217'
end
function LrPhoto:getRawMetadata(key) return state[key] end
function LrPhoto:getDevelopSettings() return clone(state.settings) end
function LrPhoto:requestJpegThumbnail(width,height,cb)
    assert(width==1024 and height==1024)
    callbacks[#callbacks+1]=cb
    if callback=='immediate' or callback=='immediate-nil-handle' then cb(jpeg(1800,1200))
    elseif callback=='failure' then cb(nil,'failed')
    elseif callback=='empty' then cb('')
    elseif callback=='malformed' then cb('not a JPEG')
    elseif callback=='oversized' then cb(string.rep('x',8*1024*1024+1))
    elseif callback=='wrong-type' then cb(false)
    elseif callback=='throws' then error('SDK thumbnail exception',0) end
    if thumbnailHook then thumbnailHook() end
    if callback=='nil-handle' or callback=='immediate-nil-handle' then return nil end
    local request={}
    requestHandles[#callbacks]=request
    return request
end
function LrPhoto:applyDevelopSettings(settings)
    applyCalls=applyCalls+1
    -- 模拟 NGL 授权态瞬时不可用：前 N 次抛出与 LR 完全同文的授权错误。
    if licenseFailures and licenseFailures>0 then
        licenseFailures=licenseFailures-1
        error('Cannot apply develop settings unless Lightroom is licensed', 0)
    end
    if rejectApply then return end
    for k,v in pairs(settings) do state.settings[k]=v end
    if applyHook then applyHook(settings) end
    if concurrent then disk['/photos/a.xmp']='external writer' end
end
function catalog:getTargetPhoto() return target end
function catalog:getTargetPhotos() return selected or (target and {target} or {}) end
function catalog:withWriteAccessDo(_,fn)
    if writeStatus=='executed' then fn() end
    return writeStatus
end
sdk.LrApplication={activeCatalog=function() return active end}
sdk.LrDate={currentTime=function() return time end}
sdk.LrTasks={pcall=pcall,sleep=function(seconds)
    time=time+seconds
    if sleepHook then sleepHook() end
end}
sdk.LrPathUtils={child=function(parent,leaf) return parent..'/'..leaf end,
    parent=function(path) return path:match('^(.*)/[^/]+$') end,
    leafName=function(path) return path:match('([^/]+)$') end,
    getStandardFilePath=function(name) assert(name=='temp'); return '/tmp' end}
sdk.LrFileUtils={
    exists=function(path) return disk[path]~=nil and 'file' or directories[path] and 'directory' or nil end,
    createAllDirectories=function(path) directories[path]=true; createCount=createCount+1; return true,true end,
    delete=function(path)
        if deniedDelete and path:find(deniedDelete,1,true) then return false end
        disk[path]=nil; directories[path]=nil
        for k in pairs(disk) do if k:sub(1,#path+1)==path..'/' then disk[k]=nil end end
        return true
    end,
    move=function(source,destination)
        moves=moves+1
        if destination==failedMove or disk[source]==nil or disk[destination]~=nil then return false end
        disk[destination],disk[source]=disk[source],nil
        return true
    end,
    directoryEntries=function(parent)
        local entries={}
        for path in pairs(disk) do if sdk.LrPathUtils.parent(path)==parent then entries[#entries+1]=path end end
        local i=0
        return function() i=i+1; return entries[i] end
    end,
}
sdk.LrExportSession=function(args)
    exportCount=exportCount+1
    assert(#args.photosToExport==1 and args.photosToExport[1]==LrPhoto)
    assert(args.exportSettings.LR_size_maxWidth==1024 and args.exportSettings.LR_size_doConstrain)
    assert(args.exportSettings.LR_format=='JPEG' and args.exportSettings.LR_export_colorSpace=='sRGB')
    assert(args.exportSettings.LR_reimportExportedPhoto==false)
    local path=args.exportSettings.export_destinationPathPrefix..'/preview.jpg'
    return {
        doExportOnCurrentTask=function()
            renderCount=renderCount+1
            disk[path]=renderBytes or jpeg(1024,683)
            if exportHook then exportHook() end
        end,
        renditions=function()
            local count=0
            return function()
                count=count+1
                local expected=exportFailure=='multiple' and 2 or exportFailure=='none' and 0 or 1
                if count>expected then return end
                return count, {waitForRender=function()
                    if exportFailure=='render' then return false,'render failed' end
                    if exportFailure=='outside' then return true,'/photos/a.nef' end
                    if exportFailure=='missing' then disk[path]=nil end
                    return true,path
                end}
            end
        end,
    }
end
_G.import=function(name) return assert(sdk[name],name) end
_G.WIN_ENV=false
io.open=function(path,mode)
    if mode=='wb' then
        if deniedWrite then return nil,'permission denied' end
        writes=writes+1; disk[path]=''
        return {write=function(_,s) disk[path]=disk[path]..s; return true end, close=function() return true end}
    end
    if not disk[path] then return nil,'missing' end
    return {read=function(_,n)
        if path:find('/tmp/',1,true) then
            previewReads=previewReads+1
            assert(n==8*1024*1024+1,'preview reads must remain bounded')
        end
        if n=='*a' then return disk[path] end; return disk[path]:sub(1,n)
    end,close=function()
        if path:find('/tmp/',1,true) then previewCloses=previewCloses+1 end
        return true
    end}
end
Base64.encode=function(bytes)
    encodeCount=encodeCount+1; encodedBytes=bytes
    return realEncode(bytes)
end
local Context=require 'PhotoContext'
Sync=require 'SidecarSync'
Sync.run=function(after,updated)
    syncCalls=syncCalls+1
    assert(disk['/photos/a.xmp']==updated,'sync only after committed bytes')
    for path in pairs(disk) do assert(not path:find('.tmp',1,true),'cleanup must precede sync') end
    assert(after.photo==LrPhoto and after.catalog==catalog and after.path==state.path)
    assert(Context.assertUnchanged(after),'post-apply expected settings')
    if syncHook then return syncHook(after,updated) end
    return Sync.result('parameters_verified',{catalog_verified=true,sidecar_verified=true,dispatched=true})
end
local Apply=require 'Apply'
local Xmp=require 'Xmp'
local Sidecar=require 'Sidecar'
originalDiscard=Sidecar.discard
local function snapshot()
    local settings=clone(state.settings)
    return {photo=LrPhoto,catalog=catalog,catalogPath=catalog:getPath(),path=state.path,fileFormat=state.fileFormat,
        settings=settings,current=Params.current(settings)}
end
local function plan(confidence)
    return {analysis='高光偏亮',confidence=confidence or 'high',edits=Json.array({{param='Highlights2012',value=-30}})}
end
local tests=0
local function test(name,fn)
    reset(); local ok,err=pcall(fn)
    if not ok then
        io.open,os.rename=realOpen,realRename; Base64.encode=realEncode
        error(name..': '..tostring(err),0)
    end
    tests=tests+1; print('PASS '..name)
end
local function rejects(fn,contains)
    local before=syncCalls
    local ok,err=pcall(fn); assert(not ok,'expected rejection')
    assert(syncCalls==before,'failure must not call sync')
    if contains then assert(tostring(err):find(contains,1,true),tostring(err)) end
end

local function noTempFiles()
    for path in pairs(disk) do assert(not path:find('/tmp/',1,true)) end
    for path in pairs(directories) do assert(not path:find('/tmp/',1,true)) end
end
local function noPhotoWrites()
    assert(writes==0 and moves==0 and applyCalls==0 and syncCalls==0)
    assert(disk['/photos/a.nef']=='original image' and disk['/photos/a.xmp']==fixture)
end
local function exportedPreview(s,missing)
    local expected=Jpeg.stripMetadata(renderBytes or jpeg(1024,683))
    assert(s.thumbnailMissing==(missing and true or nil))
    local width,height=Jpeg.dimensions(expected)
    assert(s.rendered_by_lr==true and s.color_space=='sRGB' and s.width==width and s.height==height)
    assert(exportCount==1 and renderCount==1 and createCount==1)
    assert(encodeCount==1 and encodedBytes==expected and s.jpegBase64==realEncode(expected))
    assert(s.jpegBase64~=realEncode(Jpeg.stripMetadata(jpeg(1800,1200))),'never upload thumbnail bytes')
    assert(not encodedBytes:find('private GPS',1,true),'strip metadata only after rendering')
    assert(previewReads==1 and previewCloses==1)
    noTempFiles(); noPhotoWrites()
end
local function upvalue(fn,wanted)
    for i=1,20 do
        local name,value=debug.getupvalue(fn,i)
        if name==wanted then return value end
        if not name then break end
    end
    error('missing test upvalue '..wanted,0)
end

test('capture uses selected photo, constrains actual JPEG and cleans temp files',function()
    local s=Context.capture()
    exportedPreview(s,false)
    assert(time==0 and #callbacks==1)
    collectgarbage('collect')
    assert(requestHandles[1]==nil,'synchronous callback must not retain its handle')
    assert(s.photo==LrPhoto and s.current.Temp==5500 and s.jpegBase64 and s.settingsText)
    assert(exportCount==1 and createCount==1)
    assert(not s.settingsText:find('/photos',1,true))
    for path in pairs(disk) do assert(not path:find('/tmp/',1,true)) end
    for path in pairs(directories) do assert(not path:find('/tmp/',1,true)) end
    assert(disk['/photos/a.nef']=='original image')
end)
test('missing selection, virtual copy, video and missing original rejected',function()
    target=nil; rejects(function() Context.capture() end,'选择')
    target=LrPhoto; state.isVirtualCopy=true; rejects(function() Context.capture() end,'虚拟副本')
    state.isVirtualCopy=false; state.fileFormat='VIDEO'; rejects(function() Context.capture() end,'视频')
    state.fileFormat='RAW'; disk[state.path]=nil; rejects(function() Context.capture() end,'原始照片')
    assert(exportCount==0 and writes==0)
end)
for _,mode in ipairs({'failure','empty','nil-handle','never'}) do
    test('thumbnail unavailable falls back to one validated export: '..mode,function()
        callback=mode
        local s=Context.capture()
        exportedPreview(s,true)
        assert(#callbacks==1,'no thumbnail retry')
        if mode=='never' then assert(time>=20 and time<20.1) else assert(time==0) end
        local pending=upvalue(callbacks[1],'state')
        local requests=upvalue(callbacks[1],'thumbnailRequests')
        assert(not pending.active and pending.bytes==nil,'completed capture deactivates state')
        collectgarbage('collect')
        if mode=='never' then
            assert(requestHandles[1]~=nil and requests[pending]==requestHandles[1])
        else
            assert(requestHandles[1]==nil and requests[pending]==nil)
        end
        callbacks[1]('late invalid bytes')
        callbacks[1](jpeg(50,50)) -- Duplicate callbacks remain inert too.
        collectgarbage('collect')
        assert(requestHandles[1]==nil and requests[pending]==nil and pending.bytes==nil)
        exportedPreview(s,true)
    end)
end
test('synchronous thumbnail callback wins over a nil return handle',function()
    callback='immediate-nil-handle'
    exportedPreview(Context.capture(),false)
    assert(time==0)
end)
test('timed-out callback releases only its own handle during the next capture',function()
    callback='never'
    local first=Context.capture()
    exportedPreview(first,true)
    local firstBase64=first.jpegBase64
    local late=callbacks[1]
    local old=upvalue(late,'state')
    local requests=upvalue(late,'thumbnailRequests')
    local delivered=false
    renderBytes=jpeg(600,900)
    sleepHook=function()
        assert(not delivered); delivered=true
        local current=upvalue(callbacks[2],'state')
        assert(requests[old] and requests[current] and not current.done)
        late('late malformed bytes')
        assert(requests[old]==nil and requests[current] and not current.done)
        assert(not old.active and not old.done and old.bytes==nil)
        callbacks[2](jpeg(320,200))
    end
    local second=Context.capture()
    assert(delivered and second.thumbnailMissing==nil and first.thumbnailMissing==true)
    assert(second.jpegBase64==realEncode(Jpeg.stripMetadata(renderBytes)))
    assert(first.jpegBase64==firstBase64 and second.jpegBase64~=firstBase64)
    assert(exportCount==2 and renderCount==2 and encodeCount==2 and previewCloses==2)
    collectgarbage('collect')
    assert(next(requests)==nil and requestHandles[1]==nil and requestHandles[2]==nil)
    late(jpeg(1,1))
    assert(old.bytes==nil and not old.done and exportCount==2 and encodeCount==2)
    noTempFiles(); noPhotoWrites()
end)
for _,case in ipairs({{'malformed','尺寸信息无效'},{'oversized','8 MiB'},
    {'wrong-type','有效的 JPEG'},{'throws','SDK thumbnail exception'}}) do
    test('unexpected thumbnail failure remains fatal: '..case[1],function()
        callback=case[1]
        rejects(function() Context.capture() end,case[2])
        assert(exportCount==0 and createCount==0 and encodeCount==0)
        local pending=upvalue(callbacks[1],'state')
        assert(not pending.active and pending.bytes==nil)
        noTempFiles(); noPhotoWrites()
    end)
end
for _,case in ipairs({{name='malformed',bytes='not a JPEG',message='尺寸信息无效'},
    {name='oversized',message='8 MiB'},{name='wrong-type',bytes=false,message='有效的 JPEG'},
    {name='valid',bytes=jpeg(320,200)},{name='nil'},{name='empty',bytes=''}}) do
    for _,cancelAtBoundary in ipairs({false,true}) do
        test('completed thumbnail at timeout boundary: '..case.name..' cancel='..tostring(cancelAtBoundary),function()
            callback='never'
            local cancelled,delivered=false,false
            sleepHook=function()
                assert(not delivered); delivered=true
                local bytes=case.name=='oversized' and string.rep('x',8*1024*1024+1) or case.bytes
                -- Callback completes while the waiter is suspended; on resume it
                -- observes the deadline too. Completed bytes must not be discarded.
                callbacks[1](bytes)
                time=20
                cancelled=cancelAtBoundary
            end
            if cancelAtBoundary or case.message then
                rejects(function() Context.capture(function() return cancelled end) end,
                    cancelAtBoundary and '取消' or case.message)
                assert(exportCount==0 and createCount==0 and encodeCount==0)
            else
                exportedPreview(Context.capture(function() return cancelled end),case.name~='valid')
            end
            assert(delivered and time==20)
            local pending=upvalue(callbacks[1],'state')
            local requests=upvalue(callbacks[1],'thumbnailRequests')
            collectgarbage('collect')
            assert(not pending.active and pending.bytes==nil and pending.done)
            assert(requestHandles[1]==nil and requests[pending]==nil)
            noTempFiles(); noPhotoWrites()
        end)
    end
end
test('pre-cancelled capture never requests a thumbnail or exports',function()
    rejects(function() Context.capture(function() return true end) end,'取消')
    assert(#callbacks==0 and exportCount==0 and encodeCount==0)
    noTempFiles(); noPhotoWrites()
end)
for _,mode in ipairs({'failure','empty','nil-handle','never','timeout-boundary'}) do
    test('cancellation wins over thumbnail unavailability: '..mode,function()
        local cancelled=false
        callback=mode=='timeout-boundary' and 'never' or mode
        if mode=='never' or mode=='timeout-boundary' then
            sleepHook=function()
                if mode=='timeout-boundary' then time=20 end
                cancelled=true
            end
        else
            thumbnailHook=function() cancelled=true end -- SDK call can yield.
        end
        rejects(function() Context.capture(function() return cancelled end) end,'取消')
        assert(exportCount==0 and createCount==0 and encodeCount==0)
        if mode=='timeout-boundary' then assert(time==20) end
        local pending=upvalue(callbacks[1],'state')
        local requests=upvalue(callbacks[1],'thumbnailRequests')
        assert(not pending.active and pending.bytes==nil)
        if callback=='never' then assert(requests[pending]~=nil) end
        callbacks[1](jpeg(100,100))
        collectgarbage('collect')
        assert(pending.bytes==nil and requests[pending]==nil and requestHandles[1]==nil)
        assert(exportCount==0 and encodeCount==0)
        noTempFiles(); noPhotoWrites()
    end)
end
for _,mode in ipairs({'failure','empty','nil-handle','never'}) do
    test('thumbnail fallback cannot hide export rendering failure: '..mode,function()
        callback,exportFailure=mode,'render'
        local result
        rejects(function() result=Context.capture() end,'预览渲染失败')
        assert(result==nil and exportCount==1 and renderCount==1 and encodeCount==0)
        assert(previewReads==0 and previewCloses==0)
        callbacks[1](jpeg(100,100))
        assert(exportCount==1 and encodeCount==0)
        noTempFiles(); noPhotoWrites()
    end)
end
for _,case in ipairs({{'outside','专用临时目录'},{'multiple','多张照片'},
    {'none','唯一的照片'},{'missing','找不到已渲染'},
    {'long-edge','1024'},{'oversized','8 MiB'},{'malformed','尺寸信息无效'},
    {'bad-metadata','元数据清理失败'}}) do
    test('thumbnail fallback preserves strict final export validation: '..case[1],function()
        callback='failure'
        exportFailure=case[1]
        if exportFailure=='long-edge' then renderBytes=jpeg(1025,683)
        elseif exportFailure=='oversized' then renderBytes=string.rep('x',8*1024*1024+1)
        elseif exportFailure=='malformed' then renderBytes='not a JPEG'
        elseif exportFailure=='bad-metadata' then
            -- Valid SOF lets dimension checks pass; metadata stripping must still reject.
            renderBytes=jpeg(1024,683):sub(1,-3)..'bad suffix'
        end
        local result
        rejects(function() result=Context.capture() end,case[2])
        assert(result==nil and exportCount==1 and renderCount==1 and encodeCount==0)
        assert(previewCloses==previewReads,'all opened preview handles must close')
        noTempFiles(); noPhotoWrites()
    end)
end
for _,stage in ipairs({'thumbnail','export'}) do
    for _,change in ipairs({'selection','catalog','path','settings','missing','cancel'}) do
        local function mutate(cancelled)
            if change=='selection' then target={localIdentifier=11}
            elseif change=='catalog' then active={}
            elseif change=='path' then state.path='/photos/b.nef'
            elseif change=='settings' then state.settings.Nested[1]=99
            elseif change=='missing' then disk['/photos/a.nef']=nil
            else cancelled.value=true end
        end
        if stage=='export' and change=='settings' then
            test('C1 rebases full settings after export and still rejects later drift',function()
                callback='failure'; exportHook=function() mutate({}) end
                local s=Context.capture()
                exportedPreview(s,true)
                assert(s.settings.Nested[1]==99 and state.settings.Nested[1]==99)
                assert(Context.assertUnchanged(s))
                state.settings.Nested[1]=100
                rejects(function() Context.assertUnchanged(s) end,'参数已改变')
                state.settings.Nested[1]=99
                assert(Context.assertUnchanged(s) and writes==0 and applyCalls==0 and syncCalls==0)
                assert(disk['/photos/a.xmp']==fixture)
            end)
        else
            test('fallback still rejects '..change..' drift during '..stage,function()
                callback='failure'
                local cancelled={value=false}
                local expected={selection='照片已切换',catalog='目录已切换',path='路径已改变',
                    settings='参数已改变',missing='原始照片',cancel='取消'}
                if stage=='thumbnail' then thumbnailHook=function() mutate(cancelled) end
                else exportHook=function() mutate(cancelled) end end
                local result
                rejects(function() result=Context.capture(function() return cancelled.value end) end,expected[change])
                assert(result==nil and writes==0 and applyCalls==0 and syncCalls==0)
                if stage=='thumbnail' then assert(exportCount==0 and encodeCount==0)
                else assert(exportCount==1 and renderCount==1) end
                assert(disk['/photos/a.xmp']==fixture)
                noTempFiles()
            end)
        end
    end
end
test('P0-1 small thumbnail is never substituted for the final oriented sRGB render',function()
    callback='never'; renderBytes=jpeg(600,900)
    sleepHook=function() callbacks[1](jpeg(200,100)) end
    local s=Context.capture()
    exportedPreview(s,false)
    assert(s.width==600 and s.height==900)
    assert(s.jpegBase64~=realEncode(Jpeg.stripMetadata(jpeg(200,100))))
end)
for _,stage in ipairs({'close','delete'}) do
    for _,mode in ipairs({'throw','false','cancel','drift'}) do
        test('P0-1 capture final cleanup '..(mode=='drift' and 'C1 rebaselines after' or 'fails closed')
            ..': '..stage..' '..mode,function()
            local savedOpen,savedDelete=io.open,sdk.LrFileUtils.delete
            local cancelled,result=false,nil
            local function interrupt()
                if mode=='throw' then error('mock cleanup failure',0)
                elseif mode=='false' then return false
                elseif mode=='cancel' then cancelled=true
                else state.settings.Nested[1]=999 end
                return true
            end
            if stage=='delete' then
                sdk.LrFileUtils.delete=function(path)
                    if path:find('/tmp/',1,true) and interrupt()==false then return false end
                    return savedDelete(path)
                end
            else
                io.open=function(path,openMode)
                    local handle=savedOpen(path,openMode)
                    if handle and path:find('/tmp/',1,true) then
                        local close=handle.close
                        handle.close=function(self)
                            if interrupt()==false then return nil end
                            return close(self)
                        end
                    end
                    return handle
                end
            end
            local ok,err=pcall(function() result=Context.capture(function() return cancelled end) end)
            io.open,sdk.LrFileUtils.delete=savedOpen,savedDelete
            if mode=='drift' then
                assert(ok,err)
                assert(result and result.settings.Nested[1]==999 and Context.assertUnchanged(result))
                state.settings.Nested[1]=1000
                rejects(function() Context.assertUnchanged(result) end,'参数已改变')
            else
                assert(not ok and result==nil and encodeCount==0)
                local expected=(mode=='throw' or mode=='false') and '清理失败' or '取消'
                assert(tostring(err):find(expected,1,true),tostring(err))
            end
            if stage~='delete' or (mode~='throw' and mode~='false') then noTempFiles() end
            noPhotoWrites()
        end)
    end
end
test('P0-1 capture rejects truthy nonboolean render success',function()
    local factory=sdk.LrExportSession
    sdk.LrExportSession=function(args)
        local session=factory(args)
        session.renditions=function()
            local done=false
            return function()
                if done then return end; done=true
                return 1,{waitForRender=function()
                    return 'true',args.exportSettings.export_destinationPathPrefix..'/preview.jpg'
                end}
            end
        end
        return session
    end
    local ok,result=pcall(Context.capture)
    sdk.LrExportSession=factory
    assert(not ok and tostring(result):find('预览渲染失败',1,true))
    assert(previewReads==0 and encodeCount==0); noTempFiles(); noPhotoWrites()
end)
test('switching selection/catalog/path or adjusting nested settings invalidates snapshot',function()
    local s=snapshot()
    target={}; rejects(function() Context.assertUnchanged(s) end,'照片已切换')
    target=LrPhoto; active={}; rejects(function() Context.assertUnchanged(s) end,'目录已切换')
    active=catalog; state.path='/photos/b.nef'; rejects(function() Context.assertUnchanged(s) end,'路径已改变')
    state.path=s.path; state.settings.Nested[1]=99; rejects(function() Context.assertUnchanged(s) end,'参数已改变')
end)
test('new SDK wrapper with the same local identifier is the same photo',function()
    local s=snapshot()
    target={localIdentifier=10,getRawMetadata=LrPhoto.getRawMetadata,getDevelopSettings=LrPhoto.getDevelopSettings}
    assert(Context.assertUnchanged(s))
    target={localIdentifier=11}
    rejects(function() Context.assertUnchanged(s) end,'照片已切换')
end)
test('nil primary falls back only to the unique selected photo for capture and Apply',function()
    target,selected=nil,{LrPhoto}
    local s=Context.capture()
    assert(s.photo==LrPhoto and s.catalogPath=='/catalog/main.lrcat')
    assert(Apply.run(s,plan(),false).count==1 and applyCalls==1 and syncCalls==1)
end)
test('multiselect and ambiguous selection reject capture and Apply before staging',function()
    for _,primary in ipairs({LrPhoto,false}) do
        for _,selection in ipairs({{LrPhoto,{localIdentifier=11}},{[1]=LrPhoto,[3]={localIdentifier=11}},
            {only=LrPhoto},{}}) do
            reset(); target=primary~=false and primary or nil; selected=selection
            rejects(function() Context.capture() end,'选择')
            rejects(function() Apply.run(snapshot(),plan(),false) end)
            assert(writes==0 and applyCalls==0 and exportCount==0 and syncCalls==0)
        end
    end
end)
test('non-nil primary is not silently replaced by singleton fallback',function()
    selected={LrPhoto}; target={localIdentifier=99}
    rejects(function() Apply.run(snapshot(),plan(),false) end,'选择不一致')
    assert(writes==0 and applyCalls==0)
end)
test('catalog path change invalidates even the same catalog handle',function()
    local s=snapshot(); catalog.getPath=function() return '/catalog/other.lrcat' end
    rejects(function() Apply.run(s,plan(),false) end,'目录已切换')
    assert(writes==0 and applyCalls==0)
end)
test('latest same-id wrapper settings are checked instead of stale snapshot wrapper',function()
    local s=snapshot()
    target={localIdentifier=10,getRawMetadata=LrPhoto.getRawMetadata,
        getDevelopSettings=function() local t=clone(state.settings); t.Nested[1]=99; return t end}
    rejects(function() Apply.run(s,plan(),false) end,'参数已改变')
    assert(writes==0 and applyCalls==0)
end)
test('afterApply deep-copies all snapshot data and merges only planned SDK settings',function()
    local s=snapshot(); s.extra={nested={enabled=true}}
    local patch={Highlights2012=-30,WhiteBalance='Custom',Future={curves={{0,0},{255,255}}}}
    local after=Context.afterApply(s,patch)
    assert(after~=s and after.photo==s.photo and after.catalog==s.catalog and after.catalogPath==s.catalogPath)
    assert(after.settings.Highlights2012==-30 and after.settings.Temperature==5500)
    assert(Json.encode(after.settings.Nested)=='[1,2]')
    assert(Json.encode(after.settings.Future)=='{"curves":[[0,0],[255,255]]}')
    s.settings.Nested[1]=99; s.extra.nested.enabled=false; patch.Future.curves[1][1]=99
    assert(after.settings.Nested[1]==1 and after.extra.nested.enabled and after.settings.Future.curves[1][1]==0)
    after.current.Highlights2012=55
    assert(s.current.Highlights2012==0 and s.settings.Highlights2012==0)
end)
test('afterApply does not bless an unrelated catalog change',function()
    local s=snapshot(); state.settings.Nested[1]=99
    local after=Context.afterApply(s,{Highlights2012=-30})
    state.settings.Highlights2012=-30
    assert(after.settings.Nested[1]==1)
    rejects(function() Context.assertUnchanged(after) end,'参数已改变')
end)
test('afterApply inherits capture cancellation through weak keys after source collection',function()
    local cancelled=false
    local s=Context.capture(function() return cancelled end)
    local after=Context.afterApply(s,{})
    local chained=Context.afterApply(after,{})
    local refs=setmetatable({s,after,chained},{__mode='v'})
    s,after=nil,nil; collectgarbage('collect'); collectgarbage('collect')
    assert(refs[1]==nil and refs[2]==nil and refs[3]==chained,'snapshot keys must stay weak')
    assert(Context.assertUnchanged(chained))
    cancelled=true
    rejects(function() Context.assertUnchanged(chained) end,'取消')
    chained=nil; collectgarbage('collect'); collectgarbage('collect')
    assert(refs[3]==nil,'inherited cancellation must not retain derived snapshots')
end)
test('Apply passes a deep cancellation-bound post-write expectation to sync',function()
    local cancelled=false
    local s=Context.capture(function() return cancelled end)
    local checked=false
    syncHook=function(after)
        assert(Context.assertUnchanged(after))
        assert(after.settings.Nested~=s.settings.Nested and after.settings.Highlights2012==-30)
        cancelled=true
        local ok,err=pcall(Context.assertUnchanged,after)
        assert(not ok and tostring(err):find('取消',1,true)); checked=true
        return Sync.result('manual_sync_required')
    end
    local result=Apply.run(s,plan(),false)
    assert(checked and result.count==1 and applyCalls==1 and syncCalls==1)
    assert(result.sync.status=='manual_sync_required' and disk[result.backup]==fixture)
end)
test('low confidence requires approval before any disk or LR writes',function()
    rejects(function() Apply.run(snapshot(),plan('low'),false) end,'尚未确认')
    assert(writes==0 and state.settings.Highlights2012==0)
    assert(Apply.run(snapshot(),plan('low'),true).count==1)
end)
test('successful dual channel apply preserves all unrelated sidecar bytes',function()
    local result=Apply.run(snapshot(),plan(),false)
    assert(result.count==1 and state.settings.Highlights2012==-30 and syncCalls==1)
    assert(result.sync.status=='parameters_verified' and result.sync.completed==false)
    assert(disk['/photos/a.xmp.bak']==fixture)
    assert(disk['/photos/a.xmp']==fixture:gsub('crs:Highlights2012="%-24"','crs:Highlights2012="-30"'))
    assert(Xmp.parse(disk['/photos/a.xmp']).Highlights2012==-30)
    for path in pairs(disk) do assert(not path:find('.tmp',1,true)) end
end)
test('first sidecar uses RDF schema and does not invent preset identity',function()
    disk['/photos/a.xmp']=nil
    local result=Apply.run(snapshot(),plan(),false)
    assert(result.backup==nil and disk['/photos/a.xmp.bak']==nil)
    assert(Xmp.parse(disk['/photos/a.xmp']).Highlights2012==-30)
    assert(not disk['/photos/a.xmp']:find('PresetType',1,true))
end)
test('read-only output fails before LR change and backup remains safe',function()
    deniedWrite=true
    rejects(function() Apply.run(snapshot(),plan(),false) end,'权限')
    assert(state.settings.Highlights2012==0 and disk['/photos/a.xmp']==fixture)
end)
test('busy catalog does not change photo or sidecar',function()
    writeStatus='aborted'
    rejects(function() Apply.run(snapshot(),plan(),false) end,'目录正忙')
    assert(state.settings.Highlights2012==0 and disk['/photos/a.xmp']==fixture)
end)
test('SDK ignored parameter is detected and not written to sidecar',function()
    rejectApply=true
    rejects(function() Apply.run(snapshot(),plan(),false) end,'未接受目标参数')
    assert(disk['/photos/a.xmp']==fixture)
end)
test('transient license failure is retried automatically and succeeds',function()
    licenseFailures=2
    local before=time
    local result=Apply.run(snapshot(),plan(),false)
    assert(result.count==1 and state.settings.Highlights2012==-30)
    assert(time-before==4,'two retries sleep twice')
    assert(disk['/photos/a.xmp']==fixture:gsub('crs:Highlights2012="%-24"','crs:Highlights2012="-30"'))
end)
test('persistent license failure fails closed after three attempts',function()
    licenseFailures=99
    rejects(function() Apply.run(snapshot(),plan(),false) end,'授权检查连续 3 次')
    -- 照片与正式边车零改动（临时文件由 prepare 创建后必然被 discard 清理）。
    assert(state.settings.Highlights2012==0 and disk['/photos/a.xmp']==fixture)
    for path in pairs(disk) do assert(not path:find('.tmp',1,true)) end
    assert(licenseFailures==99-3,'exactly three attempts were made')
end)
test('concurrent XMP writer is never overwritten; partial success clearly signalled',function()
    concurrent=true
    rejects(function() Apply.run(snapshot(),plan(),false) end,'部分完成')
    assert(state.settings.Highlights2012==-30 and disk['/photos/a.xmp']=='external writer')
    assert(disk['/photos/a.xmp.bak']==fixture)
end)
test('replacement failure retains exact backup and recoverable original',function()
    failedMove='/photos/a.xmp'
    rejects(function() Apply.run(snapshot(),plan(),false) end,'部分完成')
    assert(disk['/photos/a.xmp.bak']==fixture)
    local recovered=false
    for path,bytes in pairs(disk) do if path:find('.previous',1,true) and bytes==fixture then recovered=true end end
    assert(recovered)
end)
test('JPEG and DNG sidecars cannot overwrite the matching RAW sidecar',function()
    assert(Sidecar.path('/photos/a.jpg','JPEG')=='/photos/a.jpg.xmp')
    assert(Sidecar.path('/photos/a.dng','DNG')=='/photos/a.dng.xmp')
    assert(Sidecar.path('/photos/a.nef','RAW')=='/photos/a.xmp')
end)
test('case handling on Windows and case-sensitive volumes',function()
    assert(Sidecar.path('/photos/a.nef')=='/photos/a.xmp')
    disk['/photos/a.XMP']='another'
    rejects(function() Sidecar.path('/photos/a.nef') end,'同时存在')
    WIN_ENV=true; assert(Sidecar.path('/photos/a.nef')=='/photos/a.xmp'); WIN_ENV=false
end)
test('zero edits and discarded edits never stage, apply or sync',function()
    for _,edits in ipairs({{},{{param='Highlights2012',value=0}},{{param='Saturation',value=101}}}) do
        local p=plan(); p.edits=Json.array(edits)
        local result=Apply.run(snapshot(),p,false)
        assert(result.count==0 and result.sync.status=='unchanged' and result.sync.completed==false)
    end
    assert(syncCalls==0 and writes==0 and moves==0 and applyCalls==0)
end)
test('byte-identical sidecar keeps count and backup without sync',function()
    local p=plan(); p.edits[1].value=-24
    local result=Apply.run(snapshot(),p,false)
    assert(result.count==1 and applyCalls==1 and syncCalls==0)
    assert(result.sync.status=='unchanged' and result.sync.completed==false)
    assert(result.backup=='/photos/a.xmp.bak' and disk[result.backup]==fixture)
    assert(disk[result.path]==fixture and state.settings.Highlights2012==-24)
end)
test('five consecutive commits each sync once with fresh expected settings and backup',function()
    for i=1,5 do
        local s=snapshot(); local before=disk['/photos/a.xmp']
        local p=plan(); p.edits[1].value=-30-i
        local result=Apply.run(s,p,false)
        assert(result.count==1 and syncCalls==i and applyCalls==i and time==0)
        assert(result.sync.status=='parameters_verified' and result.sync.completed==false)
        assert(disk[result.backup]==before and Xmp.parse(disk[result.path]).Highlights2012==-30-i)
        assert(s.settings.Highlights2012~=-30-i,'analysis snapshot remains immutable')
    end
end)
test('sync hook exception after commit is fixed manual result without replay or backup change',function()
    syncHook=function() error('Cannot apply develop settings unless Lightroom is licensed SECRET',0) end
    local result=Apply.run(snapshot(),plan(),false)
    assert(syncCalls==1 and applyCalls==1 and time==0 and result.count==1)
    assert(result.sync.status=='manual_sync_required' and result.sync.completed==false)
    assert(result.sync.message=='侧载已写入；请手动执行「元数据→从文件读取元数据」，并核对 LR。勿重新应用方案。')
    assert(result.backup=='/photos/a.xmp.bak' and disk[result.backup]==fixture)
    assert(Xmp.parse(disk[result.path]).Highlights2012==-30)
end)
test('hook malformed and partial results are normalized without arbitrary messages',function()
    for _,value in ipairs({false,'SECRET',{}, {status='completed',completed=true,message='SECRET'},
        {status='parameters_verified',catalog_verified=true,sidecar_verified=true,dispatched=false,message='SECRET'}}) do
        reset(); syncHook=function() return value end
        local result=Apply.run(snapshot(),plan(),false)
        assert(syncCalls==1 and applyCalls==1 and result.count==1 and disk[result.backup]==fixture)
        assert(result.sync.status=='manual_sync_required' and result.sync.completed==false)
        assert(not result.sync.message:find('SECRET',1,true))
    end
end)
test('fixed unknown and protection diagnostics survive Apply and repeated App sanitization',function()
    local unknown='自动读回可能已发送，结果尚未确认；请先核对 LR 与侧载，勿重复触发或重新应用方案。'
        ..'核对后再决定是否手动同步。'
    local protection='自动读回已暂停以保护现有编辑；请先核对目录与侧载差异，再决定是否手动同步。勿重新应用方案。'
    for _,message in ipairs({unknown,protection}) do
        for _,dispatched in ipairs({false,true}) do
            reset()
            syncHook=function()
                return Sync.result('manual_sync_required',{message=message,dispatched=dispatched})
            end
            local result=Apply.run(snapshot(),plan(),false)
            assert(syncCalls==1 and applyCalls==1 and time==0 and result.count==1)
            assert(disk[result.backup]==fixture and Xmp.parse(disk[result.path]).Highlights2012==-30)
            local expected={status='manual_sync_required',completed=false,catalog_verified=false,
                sidecar_verified=false,dispatched=dispatched,message=message}
            for _=1,3 do
                assert(Json.encode(result.sync)==Json.encode(expected),'exact six-field diagnostic')
                result.sync=Sync.result(result.sync.status,result.sync)
            end
            assert(result.sync.message:find('先核对',1,true)<result.sync.message:find('手动',1,true))
            assert(not result.sync.message:find('请手动执行',1,true))
        end
    end
end)
test('server disabled result survives Apply without replay or successful-completion claim',function()
    syncHook=function() return Sync.result('disabled') end
    local result=Apply.run(snapshot(),plan(),false)
    assert(result.sync.status=='disabled' and result.sync.completed==false and not result.sync.dispatched)
    assert(syncCalls==1 and applyCalls==1 and time==0 and result.count==1 and disk[result.backup]==fixture)
end)
test('Apply rejects arbitrary diagnostic suffixes and metatable-provided messages',function()
    local unknown='自动读回可能已发送，结果尚未确认；请先核对 LR 与侧载，勿重复触发或重新应用方案。'
        ..'核对后再决定是否手动同步。'
    local values={{status='manual_sync_required',message=unknown..'SECRET'},
        setmetatable({status='manual_sync_required'},{__index={message=unknown,dispatched=true}})}
    for _,value in ipairs(values) do
        reset(); syncHook=function() return value end
        local result=Apply.run(snapshot(),plan(),false)
        assert(result.sync.message==Sync.result('manual_sync_required').message)
        assert(not result.sync.dispatched and syncCalls==1 and applyCalls==1 and disk[result.backup]==fixture)
    end
end)
test('commit temporary-copy cleanup failure prevents sync but retains successful writes',function()
    deniedDelete='.previous'
    local result=Apply.run(snapshot(),plan(),false)
    assert(syncCalls==0 and applyCalls==1 and result.count==1 and #result.warnings==1)
    assert(result.sync.status=='manual_sync_required' and result.sync.completed==false)
    assert(disk[result.backup]==fixture and Xmp.parse(disk[result.path]).Highlights2012==-30)
end)
test('discard failure or exception prevents sync and cannot turn committed writes into retry',function()
    for _,throws in ipairs({false,true}) do
        reset()
        Sidecar.discard=function(tx)
            originalDiscard(tx)
            if throws then error('SECRET cleanup exception',0) end
            return false
        end
        local result=Apply.run(snapshot(),plan(),false)
        assert(syncCalls==0 and applyCalls==1 and result.count==1 and #result.warnings==1)
        assert(result.sync.status=='manual_sync_required' and result.sync.completed==false)
        assert(not result.warnings[1]:find('SECRET',1,true) and disk[result.backup]==fixture)
    end
    Sidecar.discard=originalDiscard
end)
for i=14,#Params.list do
    local def=Params.list[i]
    local baseline=math.max(0,def.min)
    local targetValue=baseline+def.step
    local function singlePlan(value)
        return {analysis='A scalar contract',confidence='high',edits=Json.array({{param=def.name,value=value}})}
    end
    test('A sparse Apply preserves all other SDK/XMP fields: '..def.name,function()
        local fields={}
        for _,item in ipairs(Params.list) do
            state.settings[item.sdk]=item.name=='Temp' and 5500 or math.max(0,item.min)
            fields[#fields+1]={param=item.xmp,value=state.settings[item.sdk]}
        end
        -- Fixture construction, not one >64-field edit request.
        local original=fixture
        for _,field in ipairs(fields) do original=Xmp.merge(original,{field}) end
        disk['/photos/a.xmp']=original
        local s=snapshot(); local expected=clone(state.settings); expected[def.sdk]=targetValue
        applyHook=function(patch) assert(Json.encode(patch)==Json.encode({[def.sdk]=targetValue})) end
        local result=Apply.run(s,singlePlan(targetValue),false)
        assert(result.count==1 and applyCalls==1 and syncCalls==1 and #result.warnings==0)
        assert(Json.encode(state.settings)==Json.encode(expected) and s.settings[def.sdk]==baseline)
        local bytes,n=original:gsub('(crs:'..def.xmp..'=")[^"]*(")',function(a,b) return a..targetValue..b end)
        assert(n==1 and disk[result.path]==bytes and disk[result.backup]==original)
        assert(Xmp.parse(disk[result.path])[def.xmp]==targetValue)
    end)
    test('A missing current is not backfilled from sidecar and no-op stays inert: '..def.name,function()
        local original=Xmp.merge(fixture,{{param=def.xmp,value=1}}); disk['/photos/a.xmp']=original
        assert(state.settings[def.sdk]==nil and snapshot().current[def.name]==nil)
        local result=Apply.run(snapshot(),singlePlan(1),false)
        assert(result.count==0 and #result.warnings==1 and state.settings[def.sdk]==nil)
        state.settings[def.sdk]=baseline
        result=Apply.run(snapshot(),singlePlan(baseline),false)
        assert(result.count==0 and #result.warnings==0)
        assert(applyCalls==0 and syncCalls==0 and writes==0 and moves==0 and disk['/photos/a.xmp']==original)
    end)
    test('A invalid targets never stage or apply: '..def.name,function()
        state.settings[def.sdk]=baseline
        for _,value in ipairs({def.min-1,def.max+1,def.min+def.step/2,'1',false,{},Json.null,0/0,math.huge,-math.huge}) do
            local result=Apply.run(snapshot(),singlePlan(value),false)
            assert(result.count==0 and #result.warnings==1 and state.settings[def.sdk]==baseline)
        end
        assert(applyCalls==0 and syncCalls==0 and writes==0 and moves==0 and disk['/photos/a.xmp']==fixture)
    end)
    for _,mode in ipairs({'ignored','missing','near','string','false','nan','infinite'}) do
        test('A Apply rejects '..mode..' readback without sidecar commit: '..def.name,function()
            state.settings[def.sdk]=baseline
            if mode=='ignored' then rejectApply=true else
                applyHook=function()
                    local values={near=targetValue+.00001,string=tostring(targetValue),['false']=false,nan=0/0,infinite=math.huge}
                    state.settings[def.sdk]=values[mode]
                end
            end
            rejects(function() Apply.run(snapshot(),singlePlan(targetValue),false) end,'未接受目标参数 '..def.sdk)
            -- prepare() installs the exact backup before the SDK write; commit()
            -- must never replace the live sidecar after a failed readback.
            assert(applyCalls==1 and syncCalls==0 and disk['/photos/a.xmp']==fixture and moves==1)
            assert(disk['/photos/a.xmp.bak']==fixture)
            for path in pairs(disk) do assert(not path:find('.tmp',1,true)) end
        end)
    end
end
test('B post-write expectation tolerates only requested curve rounding, never original drift',function()
    state.settings.ToneCurvePV2012={0,0,100,90,255,255}
    state.settings.ToneCurvePV2012Red={0,0,100,90,255,255}
    local s=snapshot()
    local after=Context.afterApply(s,{ToneCurvePV2012={0,0,100,91,255,255},ToneCurveName2012='Custom'})
    state.settings.ToneCurvePV2012[4]=91.0000005
    state.settings.ToneCurveName2012='Custom'
    assert(Context.assertUnchanged(after))
    assert(Context.assertUnchanged(Context.afterApply(after,{})))
    state.settings.ToneCurvePV2012Red[4]=90.0000005
    rejects(function() Context.assertUnchanged(after) end,'参数已改变')
    state.settings=clone(s.settings); state.settings.ToneCurvePV2012[4]=90.0000005
    rejects(function() Context.assertUnchanged(s) end,'参数已改变')
end)
test('B queued curve Apply callback cannot write after task completion',function()
    state.settings.ToneCurvePV2012={0,0,255,255}
    local originalGate=catalog.withWriteAccessDo
    local callback
    catalog.withWriteAccessDo=function(_,_,fn) callback=fn; return 'queued' end
    local p=plan(); p.edits=Json.array({{param='ToneCurvePV2012',value={0,0,100,90,255,255}}})
    rejects(function() Apply.run(snapshot(),p,true) end,'未执行曲线写入事务')
    assert(applyCalls==0 and callback and disk['/photos/a.xmp']==fixture)
    callback(); assert(applyCalls==0 and disk['/photos/a.xmp']==fixture)
    catalog.withWriteAccessDo=originalGate
end)
local renames=0
os.rename=function(source,destination)
    renames=renames+1
    if destination==failedMove then return nil,'denied' end
    assert(disk[source] and source:match('^/photos/') and destination=='/photos/a.xmp')
    assert(disk['/photos/a.xmp.bak']==disk[destination] or disk[destination]==nil)
    disk[destination],disk[source]=disk[source],nil
    return true
end
local function curvePlan(name,value)
    if value==nil then value={0,0,100,90,255,255} end
    return {analysis='B curve contract',confidence='high',edits=Json.array({{param=name,value=value}})}
end
local function curveSetup(name)
    state.settings[name]={0,0,255,255}
    state.settings.ToneCurveName2012='Linear'
end
local function inCurveSandbox(mode,fn)
    local savedOs=os
    local savedRename=savedOs and savedOs.rename
    if mode=='rename-nil' then savedOs.rename=nil else _G.os=nil end
    local ok,err=pcall(fn)
    _G.os=savedOs
    if savedOs then savedOs.rename=savedRename end
    assert(ok,err)
end
local historicalCurves={
    {'nonstandard endpoints',{1,2,255,254}},
    {'descending y',{0,0,100,180,200,90,255,255}},
    {'descending x',{0,0,160,80,100,120,255,255}},
    {'duplicate x',{0,0,0,90,255,255}},
    {'one point',{12,34}},
    {'outside target range',{-1,256}},
    {'over 64 points',{}},
}
for point=0,64 do
    local value=historicalCurves[#historicalCurves][2]
    value[#value+1]=point*255/64; value[#value+1]=point*255/64
end
for _,def in ipairs(Params.curves) do
    for index,target in ipairs({{0,24,128,140,255,255},{0,0,128,100,255,230},
        {0,24,128,100,255,230},{0,1,255,255},{0,0,255,254}}) do
        test('P0-2 free endpoints confirmed SDK/XMP and unrequested preservation '..def.name..'/'..index,function()
            for _,other in ipairs(Params.curves) do curveSetup(other.name) end
            local s=snapshot(); local expected=clone(state.settings)
            local original=disk['/photos/a.xmp']
            rejects(function() Apply.run(s,curvePlan(def.name,target),false) end,'尚未确认')
            assert(applyCalls==0 and disk['/photos/a.xmp']==original)
            expected[def.name]=clone(target); expected.ToneCurveName2012='Custom'
            local result=Apply.run(s,curvePlan(def.name,target),true)
            assert(result.count==1 and applyCalls==1 and syncCalls==1)
            assert(Json.encode(state.settings)==Json.encode(expected))
            assert(Params.curveEqual(Xmp.parse(disk[result.path])[def.name],target))
            assert(Xmp.parse(disk[result.path]).ToneCurveName2012=='Custom')
            assert(disk[result.backup]==original and s.settings[def.name][2]==0)
        end)
    end
    for _,coordinate in ipairs({2,6}) do
        for _,delta in ipairs({0.0000005,0.000002}) do
            test('P0-2 free Y strict Apply readback '..def.name..'/'..coordinate..'/'..delta,function()
                curveSetup(def.name)
                local target={0,24,128,140,255,230}
                local original=disk['/photos/a.xmp']; local beforeRenames=renames
                applyHook=function(patch)
                    assert(Json.encode(patch[def.name])==Json.encode(target))
                    state.settings[def.name][coordinate]=target[coordinate]+delta
                end
                if delta<0.000001 then
                    local result=Apply.run(snapshot(),curvePlan(def.name,target),true)
                    assert(result.count==1 and applyCalls==1 and syncCalls==1)
                    assert(Json.encode(Xmp.parse(disk[result.path])[def.name])==Json.encode(target))
                    assert(state.settings[def.name][coordinate]==target[coordinate]+delta)
                else
                    rejects(function() Apply.run(snapshot(),curvePlan(def.name,target),true) end,'未接受目标曲线')
                    assert(applyCalls==1 and syncCalls==0 and renames==beforeRenames)
                    assert(disk['/photos/a.xmp']==original and disk['/photos/a.xmp.bak']==original)
                end
            end)
        end
    end
    test('B read-only capture, confirmation, SDK/XMP roundtrip: '..def.name,function()
        curveSetup(def.name)
        local s=Context.capture(); local original=disk['/photos/a.xmp']
        assert(Params.curveEqual(s.current[def.name],state.settings[def.name]))
        assert(s.settingsText:find(def.name..' = [0,0,255,255]',1,true) and applyCalls==0)
        rejects(function() Apply.run(s,curvePlan(def.name),false) end,'尚未确认')
        assert(applyCalls==0 and disk['/photos/a.xmp']==original)
        local expected=clone(state.settings); expected[def.name]={0,0,100,90,255,255}; expected.ToneCurveName2012='Custom'
        local beforeRenames=renames
        local result=Apply.run(s,curvePlan(def.name),true)
        assert(result.count==1 and applyCalls==1 and renames==beforeRenames+1 and syncCalls==1)
        assert(Json.encode(state.settings)==Json.encode(expected))
        assert(Params.curveEqual(Xmp.parse(disk[result.path])[def.name],expected[def.name]))
        assert(Xmp.parse(disk[result.path]).ToneCurveName2012=='Custom' and disk[result.backup]==original)
        assert(s.settings[def.name][3]==255 and s.settings.ToneCurveName2012=='Linear')
    end)
    for _,spec in ipairs(historicalCurves) do
        test('D31 historical current permits scalar preservation and confirmed target '..def.name..'/'..spec[1],function()
            local legacy=spec[2]
            assert(Params.validateSdkCurve(legacy) and not Params.validateCurve(legacy))
            state.settings[def.name]=clone(legacy); state.settings.ToneCurveName2012='Legacy'; state.settings.Dehaze=0
            local other=def.name=='ToneCurvePV2012Blue' and 'ToneCurvePV2012Red' or 'ToneCurvePV2012Blue'
            state.settings[other]={-1,256}
            local points=''
            for i=1,#legacy,2 do points=points..'<rdf:li>'..legacy[i]..', '..legacy[i+1]..'</rdf:li>' end
            local xml='<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                ..'<rdf:Description xmlns:crs="'..Xmp.namespace..'" crs:Dehaze="0" crs:ToneCurveName2012="Legacy">'
                ..'<crs:'..def.name..'><rdf:Seq>'..points..'</rdf:Seq></crs:'..def.name..'>'
                ..'<crs:'..other..'><rdf:Seq><rdf:li>-1, 256</rdf:li></rdf:Seq></crs:'..other..'>'
                ..'</rdf:Description></rdf:RDF></x:xmpmeta>'
            disk['/photos/a.xmp']=xml
            local s=Context.capture(); local before=Json.encode(s.settings)
            assert(Json.encode(s.current[def.name])==Json.encode(legacy))
            assert(s.settingsText:find(Json.encode(legacy),1,true) and s.settingsText:find('历史 SDK 观测',1,true))
            local p={analysis='A scalar only',confidence='high',edits=Json.array({{param='Dehaze',value=1}})}
            local scalar=Apply.run(s,p,false)
            assert(scalar.count==1 and applyCalls==1 and syncCalls==1 and state.settings.Dehaze==1)
            assert(Json.encode(state.settings[def.name])==Json.encode(legacy) and state.settings.ToneCurveName2012=='Legacy')
            local scalarXml=xml:gsub('crs:Dehaze="0"','crs:Dehaze="1"')
            assert(disk[scalar.path]==scalarXml and disk[scalar.backup]==xml)
            assert(Json.encode(s.settings)==before)
            local nextSnapshot=Context.capture(); local staged=writes
            rejects(function() Apply.run(nextSnapshot,curvePlan(def.name),false) end,'尚未确认')
            assert(applyCalls==1 and writes==staged and disk['/photos/a.xmp']==scalarXml)
            local expected=clone(nextSnapshot.settings); expected[def.name]={0,0,100,90,255,255}; expected.ToneCurveName2012='Custom'
            applyHook=function(patch)
                assert(Json.encode(patch)==Json.encode({[def.name]=expected[def.name],ToneCurveName2012='Custom'}))
            end
            local beforeRenames=renames
            local result=Apply.run(nextSnapshot,curvePlan(def.name),true)
            assert(result.count==1 and #result.warnings==0 and applyCalls==2 and syncCalls==2 and renames==beforeRenames+1)
            assert(result.sync.status=='parameters_verified' and Json.encode(state.settings)==Json.encode(expected))
            local parsed=Xmp.parse(disk[result.path])
            assert(Params.curveEqual(parsed[def.name],expected[def.name]) and parsed.ToneCurveName2012=='Custom')
            assert(Params.curveEqual(parsed[other],{-1,256}) and disk[result.backup]==scalarXml)
            assert(Json.encode(nextSnapshot.settings[def.name])==Json.encode(legacy) and Json.encode(s.settings)==before)
            local bytes,staged=disk[result.path],writes
            local noop=Apply.run(snapshot(),curvePlan(def.name),false)
            assert(noop.count==0 and #noop.warnings==0 and applyCalls==2 and writes==staged and disk[result.path]==bytes)
        end)
    end
    for _,delta in ipairs({0.0000005,0.000002}) do
        test('D31 strict Apply readback allows only tolerable boundary rounding '..def.name..'/'..delta,function()
            curveSetup(def.name)
            local target={0,0,0.0000005,0,100,0,255,255}
            local observed={-delta,delta,0,0,100,-delta,255+delta,255-delta}
            local beforeRenames,original=renames,disk['/photos/a.xmp']
            local s=snapshot()
            applyHook=function(patch)
                assert(Json.encode(patch[def.name])==Json.encode(target))
                state.settings[def.name]=clone(observed)
            end
            if delta<0.000001 then
                local result=Apply.run(s,curvePlan(def.name,target),true)
                assert(result.count==1 and renames==beforeRenames+1 and applyCalls==1)
                assert(result.sync.status=='parameters_verified' and syncCalls==1)
                assert(Json.encode(Xmp.parse(disk[result.path])[def.name])==Json.encode(target))
                assert(Json.encode(state.settings[def.name])==Json.encode(observed))
                local after=Context.afterApply(s,{[def.name]=target,ToneCurveName2012='Custom'})
                assert(Context.assertUnchanged(after) and not Params.validateCurve(observed))
                assert(Apply.run(snapshot(),curvePlan(def.name,target),true).count==0 and applyCalls==1)
            else
                rejects(function() Apply.run(s,curvePlan(def.name,target),true) end,'未接受目标曲线')
                assert(applyCalls==1 and renames==beforeRenames and disk['/photos/a.xmp']==original)
            end
        end)
    end
    test('B same curve derives Custom then becomes zero-write noop: '..def.name,function()
        curveSetup(def.name)
        local result=Apply.run(snapshot(),curvePlan(def.name,{0,0,255,255}),true)
        assert(result.count==1 and state.settings.ToneCurveName2012=='Custom' and applyCalls==1)
        local before,staged=disk['/photos/a.xmp'],writes
        result=Apply.run(snapshot(),curvePlan(def.name,{0,0,255,255}),false)
        assert(result.count==0 and applyCalls==1 and writes==staged and disk['/photos/a.xmp']==before)
    end)
    for _,mode in ipairs({'ignored','missing','name','nested','string','nan','infinite','sparse','near','unrequested','added','argument-mutation'}) do
        test('B fails strict readback '..def.name..'/'..mode,function()
            curveSetup(def.name)
            local original=disk['/photos/a.xmp']; local beforeRenames=renames
            applyHook=function(patch)
                if mode=='name' then state.settings.ToneCurveName2012='Linear'
                elseif mode=='unrequested' then state.settings.Nested[1]=99
                elseif mode=='added' then
                    local other=def.name=='ToneCurvePV2012Blue' and 'ToneCurvePV2012Green' or 'ToneCurvePV2012Blue'
                    state.settings[other]={0,0,255,255}
                elseif mode=='argument-mutation' then patch[def.name][4]=89
                else
                    local bad={ignored={0,0,255,255},nested={{0,0},{255,255}},string='0,0,255,255',
                        nan={0,0,100,0/0,255,255},infinite={0,0,100,math.huge,255,255},
                        sparse={[1]=0,[2]=0,[5]=255,[6]=255},near={0,0,100,90.00001,255,255}}
                    state.settings[def.name]=bad[mode]
                end
            end
            local message=mode=='name' and '未接受 ToneCurveName2012'
                or mode=='unrequested' and '未请求字段 Nested'
                or mode=='added' and '未请求字段' or '未接受目标曲线 '..def.name
            rejects(function() Apply.run(snapshot(),curvePlan(def.name),true) end,message)
            assert(applyCalls==1 and renames==beforeRenames and disk['/photos/a.xmp']==original)
            assert(disk['/photos/a.xmp.bak']==original and syncCalls==0)
            for path in pairs(disk) do assert(not path:find('.tmp',1,true)) end
        end)
    end
    test('B unavailable and invalid curves leave all bytes unchanged: '..def.name,function()
        local original=disk['/photos/a.xmp']
        assert(Apply.run(snapshot(),curvePlan(def.name),true).count==0)
        curveSetup(def.name)
        for _,value in ipairs({{},{{0,0},{255,255}},{0,0,255},'curve',false,{0,0,100,90,255,255,extra=1}}) do
            assert(Apply.run(snapshot(),curvePlan(def.name,value),true).count==0)
        end
        assert(applyCalls==0 and writes==0 and disk['/photos/a.xmp']==original)
    end)
end
for _,withComposite in ipairs({false,true}) do
    test('P0-2 RGB subtractive mix requires confirmation and preserves all other fields '..tostring(withComposite),function()
        local targets={ToneCurvePV2012Red={0,0,128,100,255,230},
            ToneCurvePV2012Green={0,0,128,110,255,235},ToneCurvePV2012Blue={0,0,128,115,255,240}}
        if withComposite then targets.ToneCurvePV2012={0,24,128,140,255,255} end
        for _,def in ipairs(Params.curves) do curveSetup(def.name) end
        local s=snapshot(); local expected=clone(state.settings); local original=disk['/photos/a.xmp']
        local p={analysis='RGB subtractive mix',confidence='high',edits=Json.array()}
        for _,def in ipairs(Params.curves) do
            if targets[def.name] then
                p.edits[#p.edits+1]={param=def.name,value=targets[def.name]}
                expected[def.name]=clone(targets[def.name])
            end
        end
        expected.ToneCurveName2012='Custom'
        rejects(function() Apply.run(s,p,false) end,'尚未确认')
        assert(applyCalls==0 and writes==0 and disk['/photos/a.xmp']==original)
        applyHook=function(patch)
            local exact=clone(targets); exact.ToneCurveName2012='Custom'
            assert(Json.encode(patch)==Json.encode(exact))
        end
        local result=Apply.run(s,p,true)
        assert(result.count==(withComposite and 4 or 3) and applyCalls==1 and syncCalls==1)
        assert(Json.encode(state.settings)==Json.encode(expected) and disk[result.backup]==original)
        local parsed=Xmp.parse(disk[result.path])
        for name,target in pairs(targets) do assert(Json.encode(parsed[name])==Json.encode(target)) end
        assert(parsed.ToneCurveName2012=='Custom')
        assert(Apply.run(snapshot(),p,false).count==0 and applyCalls==1)
    end)
end
test('B all four curves and scalar apply in one patch; no omitted fields filled',function()
    local p={analysis='all channels',confidence='medium',edits=Json.array()}
    for i,def in ipairs(Params.curves) do
        curveSetup(def.name); p.edits[#p.edits+1]={param=def.name,value={0,0,100,80+i,255,255}}
    end
    p.edits[#p.edits+1]={param='Exposure2012',value=1}
    local s=snapshot(); local result=Apply.run(s,p,true)
    assert(result.count==5 and applyCalls==1 and state.settings.Exposure2012==1)
    local parsed=Xmp.parse(disk[result.path])
    for _,def in ipairs(Params.curves) do assert(Params.curveEqual(parsed[def.name],state.settings[def.name])) end
    assert(state.settings.Nested[1]==s.settings.Nested[1] and state.settings.Temperature==s.settings.Temperature)
end)
test('B curve write preserves absent channels in a newly created XMP',function()
    curveSetup('ToneCurvePV2012Red'); disk['/photos/a.xmp']=nil
    local result=Apply.run(snapshot(),curvePlan('ToneCurvePV2012Red'),true)
    local values=Xmp.parse(disk[result.path])
    assert(values.ToneCurvePV2012==nil and values.ToneCurvePV2012Green==nil and values.ToneCurvePV2012Blue==nil)
    assert(state.settings.ToneCurvePV2012==nil and values.ToneCurveName2012=='Custom')
end)
for _,def in ipairs(Params.curves) do
    test('Curve write derives SDK-only EnableToneCurve=true and plain Lua array when panel disabled: '..def.name,function()
        curveSetup(def.name)
        state.settings.EnableToneCurve=false
        local target={0,2,64,58,128,134,192,200,255,253}
        local sawPlain=false
        applyHook=function(patch)
            assert(patch.EnableToneCurve==true and patch.ToneCurveName2012=='Custom')
            assert(getmetatable(patch[def.name])==nil,'SDK curve patch must be plain Lua array')
            assert(Json.encode(patch[def.name])==Json.encode(target))
            sawPlain=true
        end
        local result=Apply.run(snapshot(),curvePlan(def.name,target),true)
        assert(sawPlain and result.count==1 and applyCalls==1 and syncCalls==1)
        assert(result.sync.status=='parameters_verified')
        assert(state.settings.EnableToneCurve==true and state.settings.ToneCurveName2012=='Custom')
        assert(not disk[result.path]:find('EnableToneCurve',1,true),'EnableToneCurve must stay SDK-only, never in XMP')
        local before,staged=disk[result.path],writes
        local noop=Apply.run(snapshot(),curvePlan(def.name,target),false)
        assert(noop.count==0 and applyCalls==1 and writes==staged and disk[result.path]==before)
    end)
    test('Same curve with Custom name still enables disabled ToneCurve panel: '..def.name,function()
        curveSetup(def.name)
        local target={0,30,54,62,176,164,255,224}
        state.settings[def.name]=clone(target)
        state.settings.ToneCurveName2012='Custom'
        state.settings.EnableToneCurve=false
        local result=Apply.run(snapshot(),curvePlan(def.name,target),true)
        assert(result.count==1 and applyCalls==1 and state.settings.EnableToneCurve==true)
        assert(not disk[result.path]:find('EnableToneCurve',1,true))
    end)
    test('Curve readback rejects ignored EnableToneCurve and leaves sidecar uncommitted: '..def.name,function()
        curveSetup(def.name)
        state.settings.EnableToneCurve=false
        local original,beforeRenames=disk['/photos/a.xmp'],renames
        applyHook=function() state.settings.EnableToneCurve=false end
        rejects(function() Apply.run(snapshot(),curvePlan(def.name),true) end,'未接受 EnableToneCurve')
        assert(applyCalls==1 and renames==beforeRenames and disk['/photos/a.xmp']==original and syncCalls==0)
    end)
    test('Curve write omits EnableToneCurve when panel is already true: '..def.name,function()
        curveSetup(def.name)
        state.settings.EnableToneCurve=true
        applyHook=function(patch)
            assert(patch.EnableToneCurve==nil and getmetatable(patch[def.name])==nil)
        end
        local result=Apply.run(snapshot(),curvePlan(def.name),true)
        assert(result.count==1 and applyCalls==1 and state.settings.EnableToneCurve==true)
    end)
end
for _,mode in ipairs({'rename-nil','os-nil'}) do
    test('P11 sandbox four-channel create and protected replacement: '..mode,function()
        inCurveSandbox(mode,function()
            local p={analysis='P11 sandbox four channels',confidence='high',edits=Json.array()}
            for i,def in ipairs(Params.curves) do
                curveSetup(def.name)
                p.edits[#p.edits+1]={param=def.name,value={0,1,100,80+i,255,254}}
            end
            disk['/photos/a.xmp']=nil
            local first=Apply.run(snapshot(),p,true)
            assert(first.count==4 and first.backup==nil and applyCalls==1 and syncCalls==1 and moves==1)
            assert(disk['/photos/a.xmp.bak']==nil)
            local firstBytes=disk[first.path]
            for i,edit in ipairs(p.edits) do edit.value={0,2,110,90+i,255,253} end
            local second=Apply.run(snapshot(),p,true)
            assert(second.count==4 and applyCalls==2 and syncCalls==2 and moves==4)
            assert(disk[second.backup]==firstBytes)
            local values=Xmp.parse(disk[second.path])
            for _,edit in ipairs(p.edits) do assert(Params.curveEqual(values[edit.param],edit.value)) end
            for path in pairs(disk) do
                assert(not path:find('.tmp',1,true) and not path:find('.previous',1,true))
            end
        end)
    end)
end
test('P11 prepare detects drift before staging with zero SDK writes',function()
    inCurveSandbox('rename-nil',function()
        disk['/photos/a.xmp']='external before prepare'
        local updated=Xmp.merge(fixture,{{param='ToneCurvePV2012',value={0,0,100,90,255,255}}})
        rejects(function() Sidecar.prepare('/photos/a.xmp',fixture,updated,true) end,'重新分析')
        assert(writes==0 and moves==0 and applyCalls==0 and syncCalls==0)
        assert(disk['/photos/a.xmp']=='external before prepare' and disk['/photos/a.xmp.bak']==nil)
    end)
end)
test('P11 sandbox detects commit-time drift without replacing external bytes',function()
    inCurveSandbox('rename-nil',function()
        curveSetup('ToneCurvePV2012'); concurrent=true
        rejects(function() Apply.run(snapshot(),curvePlan('ToneCurvePV2012'),true) end,'部分完成')
        assert(applyCalls==1 and syncCalls==0 and disk['/photos/a.xmp']=='external writer')
        assert(disk['/photos/a.xmp.bak']==fixture)
        for path in pairs(disk) do assert(not path:find('.previous',1,true)) end
    end)
end)
test('P11 sandbox detects drift after old move and restores the observed bytes',function()
    inCurveSandbox('rename-nil',function()
        curveSetup('ToneCurvePV2012')
        local fileMove=sdk.LrFileUtils.move
        sdk.LrFileUtils.move=function(source,destination)
            local moved=fileMove(source,destination)
            if moved and destination:find('.previous',1,true) then disk[destination]='external after old move' end
            return moved
        end
        local ok,err=pcall(Apply.run,snapshot(),curvePlan('ToneCurvePV2012'),true)
        sdk.LrFileUtils.move=fileMove
        assert(not ok and tostring(err):find('部分完成',1,true) and tostring(err):find('并发修改',1,true))
        assert(tostring(err):find('恢复至',1,true))
        assert(applyCalls==1 and syncCalls==0 and disk['/photos/a.xmp']=='external after old move')
        assert(disk['/photos/a.xmp.bak']==fixture)
        for path in pairs(disk) do
            assert(not path:find('.tmp',1,true) and not path:find('.previous',1,true))
        end
    end)
end)
test('P11 sandbox staged replacement failure rolls back old without SDK replay',function()
    inCurveSandbox('rename-nil',function()
        curveSetup('ToneCurvePV2012')
        local fileMove=sdk.LrFileUtils.move
        sdk.LrFileUtils.move=function(source,destination)
            if destination=='/photos/a.xmp' and source:find('.tmp',1,true)
                and not source:find('.previous',1,true) then return false end
            return fileMove(source,destination)
        end
        local ok,err=pcall(Apply.run,snapshot(),curvePlan('ToneCurvePV2012'),true)
        sdk.LrFileUtils.move=fileMove
        assert(not ok and tostring(err):find('部分完成',1,true) and tostring(err):find('恢复至',1,true))
        assert(tostring(err):find('/photos/a.xmp',1,true))
        assert(applyCalls==1 and syncCalls==0 and disk['/photos/a.xmp']==fixture)
        assert(disk['/photos/a.xmp.bak']==fixture)
        for path in pairs(disk) do
            assert(not path:find('.tmp',1,true) and not path:find('.previous',1,true))
        end
    end)
end)
test('P11 missing SDK move fails in prepare before any curve write',function()
    curveSetup('ToneCurvePV2012')
    local fileMove=sdk.LrFileUtils.move
    sdk.LrFileUtils.move=nil
    local ok,err=pcall(Apply.run,snapshot(),curvePlan('ToneCurvePV2012'),true)
    sdk.LrFileUtils.move=fileMove
    assert(not ok and tostring(err):find('LrFileUtils.exists/move/delete',1,true))
    assert(writes==0 and moves==0 and applyCalls==0 and syncCalls==0)
    assert(disk['/photos/a.xmp']==fixture and disk['/photos/a.xmp.bak']==nil)
end)
for _,mode in ipairs({'rename','concurrent','throw','license'}) do
    test('B atomic replacement or unknown SDK outcome never replays: '..mode,function()
        curveSetup('ToneCurvePV2012')
        if mode=='rename' then failedMove='/photos/a.xmp'
        elseif mode=='concurrent' then concurrent=true
        elseif mode=='license' then licenseFailures=1
        else applyHook=function() error('unknown SDK outcome') end end
        rejects(function() Apply.run(snapshot(),curvePlan('ToneCurvePV2012'),true) end)
        assert(applyCalls==1)
        assert(syncCalls==0 and disk['/photos/a.xmp']==(mode=='concurrent' and 'external writer' or fixture))
    end)
end
local function p8Plan(values)
    local edits=Json.array()
    for name,value in pairs(values) do edits[#edits+1]={param=name,value=value} end
    return {analysis='P8 typed apply',confidence='high',edits=edits}
end
local function relativeSetup()
    state.settings.Temperature,state.settings.Tint=nil,nil
    state.settings.IncrementalTemperature,state.settings.IncrementalTint=0,-.25
    state.settings.WhiteBalance='As Shot'
    disk['/photos/a.xmp']=Xmp.newDocument('15.4')
end
test('P8 relative Apply pins its companion, switches Custom and does not add Kelvin',function()
    relativeSetup()
    local result=Apply.run(snapshot(),p8Plan({IncrementalTemperature=20}),false)
    assert(result.count==1 and applyCalls==1 and syncCalls==1)
    assert(state.settings.IncrementalTemperature==20 and state.settings.IncrementalTint==-.25)
    local values=Xmp.parse(disk[result.path])
    assert(values.IncrementalTemperature==20 and values.IncrementalTint==-.25 and values.WhiteBalance=='Custom')
    assert(values.Temperature==nil and values.Tint==nil)
    local unchanged=Apply.run(snapshot(),p8Plan({IncrementalTemperature=20}),false)
    assert(unchanged.count==0 and applyCalls==1 and syncCalls==1)
end)
test('P8 unchanged relative WB never writes Custom, sidecar or SDK',function()
    relativeSetup(); state.settings.IncrementalTint=0
    local before=disk['/photos/a.xmp']
    local result=Apply.run(snapshot(),p8Plan({IncrementalTemperature=0,IncrementalTint=0}),false)
    assert(result.count==0 and writes==0 and applyCalls==0 and syncCalls==0 and moves==0)
    assert(state.settings.WhiteBalance=='As Shot' and disk['/photos/a.xmp']==before)
end)
local function p8Sidecar(attributes, body)
    return '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        ..'<rdf:Description xmlns:c="'..Xmp.namespace..'"'..attributes..'>'..body..'</rdf:Description></rdf:RDF>'
end
for _,absolute in ipairs({'Temperature','Tint'}) do
    for _,relative in ipairs({'IncrementalTemperature','IncrementalTint'}) do
        for _,relativeTarget in ipairs({false,true}) do
            for _,form in ipairs({'attribute','element','cdata','nested','self-closing','empty','whitespace','qualified'}) do
                test('P8 sidecar opposite-family conflict before staging: '..absolute..'/'..relative..'/'
                    ..tostring(relativeTarget)..'/'..form,function()
                    local name=absolute=='Temperature' and 'Temp' or 'Tint'
                    local target=absolute=='Temperature' and 6000 or 20
                    local conflict=relative
                    if relativeTarget then relativeSetup(); name,target,conflict=relative,1,absolute end
                    local bodies={element='0',cdata='<![CDATA[0]]>',nested='<rdf:Seq><rdf:li>0</rdf:li></rdf:Seq>',
                        empty='',whitespace=' \t\r\n '}
                    local body='<c:'..conflict..'>'..(bodies[form] or '')..'</c:'..conflict..'>'
                    if form=='self-closing' then body='<c:'..conflict..'/>'
                    elseif form=='qualified' then body='<c:'..conflict..' rdf:resource="0"/>' end
                    disk['/photos/a.xmp']=form=='attribute' and p8Sidecar(' c:'..conflict..'="0"','')
                        or p8Sidecar('',body)
                    local before,settings=disk['/photos/a.xmp'],Json.encode(state.settings)
                    rejects(function() Apply.run(snapshot(),p8Plan({[name]=target}),false) end,'冲突')
                    assert(writes==0 and applyCalls==0 and syncCalls==0 and moves==0 and disk['/photos/a.xmp']==before)
                    assert(Json.encode(state.settings)==settings and disk['/photos/a.xmp.bak']==nil)
                    for path in pairs(disk) do assert(not path:find('.tmp',1,true)) end
                end)
            end
        end
    end
end
test('P8 mixed WB requests never partially apply unrelated scalars',function()
    rejects(function() Apply.run(snapshot(),p8Plan({Temp=6000,IncrementalTint=1,Highlights2012=-30}),false) end,'混合')
    noPhotoWrites()
end)
for _,spec in ipairs({{'ConvertToGrayscale',true,false}, {'LensProfileEnable',0,1},
    {'AutoLateralCA',1,0},{'CameraProfile','Adobe Color','A&B <C> "D" \'E\''}}) do
    local name,old,target=unpack(spec)
    test('P8 Apply mode strict SDK target and XML output: '..name,function()
        state.settings[name]=old
        local oldText=type(old)=='boolean' and (old and 'True' or 'False') or tostring(old)
        local original=Xmp.merge(fixture,{{param=name,value=oldText}})
        disk['/photos/a.xmp']=original
        local result=Apply.run(snapshot(),p8Plan({[name]=target}),false)
        assert(result.count==1 and applyCalls==1 and syncCalls==1 and state.settings[name]==target)
        assert(type(state.settings[name])==type(target) and disk[result.backup]==original)
        local text=type(target)=='boolean' and (target and 'True' or 'False') or tostring(target)
        if name=='CameraProfile' then text='A&amp;B &lt;C&gt; &quot;D&quot; &apos;E&apos;' end
        assert(disk[result.path]:find('crs:'..name..'="'..text..'"',1,true))
        assert(Apply.run(snapshot(),p8Plan({[name]=target}),false).count==0 and applyCalls==1)
    end)
    test('P8 missing or invalid mode current cannot write: '..name,function()
        state.settings[name]=nil
        assert(Apply.run(snapshot(),p8Plan({[name]=target}),false).count==0)
        state.settings[name]={}
        assert(Apply.run(snapshot(),p8Plan({[name]=target}),false).count==0)
        noPhotoWrites()
    end)
    for _,bad in ipairs({tostring(target),{},Json.null,old,2,true,false,0.0000001,0.9999999}) do
        if bad~=target then
            test('P8 SDK mode mismatch is partial failure without sidecar commit: '..name..'/'..tostring(bad),function()
                state.settings[name]=old
                applyHook=function() state.settings[name]=bad end
                rejects(function() Apply.run(snapshot(),p8Plan({[name]=target}),false) end,'未接受目标模式')
                assert(applyCalls==1 and syncCalls==0 and disk['/photos/a.xmp']==fixture)
                for path in pairs(disk) do assert(not path:find('.tmp',1,true)) end
            end)
        end
    end
end
for _,name in ipairs({'IncrementalTemperature','IncrementalTint'}) do
    for _,bad in ipairs({'1',true,{},Json.null,2}) do
        test('P8 relative SDK wrong type or value prevents sidecar commit: '..name..'/'..tostring(bad),function()
            relativeSetup(); local before=disk['/photos/a.xmp']
            applyHook=function() state.settings[name]=bad end
            rejects(function() Apply.run(snapshot(),p8Plan({[name]=1}),false) end,'未接受目标参数')
            assert(applyCalls==1 and syncCalls==0 and disk['/photos/a.xmp']==before)
        end)
    end
    for _,delta in ipairs({.0000005,.000002}) do
        test('P8 relative SDK tolerance: '..name..'/'..delta,function()
            relativeSetup(); local before=disk['/photos/a.xmp']
            applyHook=function() state.settings[name]=1+delta end
            if delta<.000001 then
                local result=Apply.run(snapshot(),p8Plan({[name]=1}),false)
                assert(result.count==1 and applyCalls==1 and Xmp.parse(disk[result.path])[name]==1)
                -- Do not weaken D4's exact post-apply snapshot guard just because
                -- the local SDK value met the relative write tolerance.
                assert(result.sync.status=='manual_sync_required' and result.sync.completed==false)
            else
                rejects(function() Apply.run(snapshot(),p8Plan({[name]=1}),false) end,'未接受目标参数')
                assert(disk['/photos/a.xmp']==before)
            end
        end)
    end
end
for _,spec in ipairs({{'ConvertToGrayscale',false,true,'True'}, {'ConvertToGrayscale',true,false,'False'},
    {'LensProfileEnable',0,1,'1'}, {'AutoLateralCA',1,0,'0'}, {'CameraProfile','Old','01','01'},
    {'CameraProfile','Old','A&B <C> "D" \'E\'','A&amp;B &lt;C&gt; &quot;D&quot; &apos;E&apos;'}}) do
    local name,old,target,text=unpack(spec)
    for _,element in ipairs({false,true}) do
        test('P8 Apply normalizes complete mode text before staging: '..name..'/'..text..'/'..tostring(element),function()
            state.settings[name]=old
            local padded=' \t'..text..'\r\n '
            local attr=not element and (' c:'..name..'="'..padded..'"') or ''
            local body=element and ('<c:'..name..'>'..padded..'</c:'..name..'>') or ''
            local unrelated='<c:Future> 01 </c:Future><!-- unchanged -->'
            local original=p8Sidecar(attr,body..unrelated)
            disk['/photos/a.xmp']=original
            local prepare=Sidecar.prepare
            Sidecar.prepare=function(path,before,updated,atomic)
                assert(applyCalls==0 and writes==0 and before==original)
                assert(updated==p8Sidecar(not element and (' c:'..name..'="'..text..'"') or '',
                    (element and ('<c:'..name..'>'..text..'</c:'..name..'>') or '')..unrelated))
                assert(Xmp.parse(updated)[name]==target)
                return prepare(path,before,updated,atomic)
            end
            local ok,result=pcall(Apply.run,snapshot(),p8Plan({[name]=target}),false)
            Sidecar.prepare=prepare
            assert(ok,result)
            assert(result.count==1 and applyCalls==1 and syncCalls==1 and state.settings[name]==target)
            assert(Xmp.parse(disk[result.path])[name]==target and disk[result.backup]==original)
        end)
    end
    for _,form in ipairs({'cdata','nested','self-closing','qualified'}) do
        test('P8 Apply opaque mode write fails before staging: '..name..'/'..form,function()
            state.settings[name]=old
            local body='<c:'..name..'>'..(form=='cdata' and ('<![CDATA['..text..']]>')
                or ('<rdf:Seq><rdf:li>'..text..'</rdf:li></rdf:Seq>'))..'</c:'..name..'>'
            if form=='self-closing' then body='<c:'..name..'/>'
            elseif form=='qualified' then body='<c:'..name..' rdf:resource="'..text..'"/>' end
            local original=p8Sidecar('',body)
            disk['/photos/a.xmp']=original
            rejects(function() Apply.run(snapshot(),p8Plan({[name]=target}),false) end,'复合字段')
            assert(writes==0 and moves==0 and applyCalls==0 and syncCalls==0)
            assert(state.settings[name]==old and disk['/photos/a.xmp']==original and disk['/photos/a.xmp.bak']==nil)
        end)
    end
    test('P8 Apply mode decode mismatch is rejected before all file and SDK writes: '..name..'/'..text,function()
        state.settings[name]=old
        disk['/photos/a.xmp']=p8Sidecar('','')
        local before,parse=disk['/photos/a.xmp'],Xmp.parse
        Xmp.parse=function(xml) local values=parse(xml); values[name]=old; return values end
        local ok,err=pcall(Apply.run,snapshot(),p8Plan({[name]=target}),false)
        Xmp.parse=parse
        assert(not ok and tostring(err):find('模式序列化',1,true),tostring(err))
        assert(writes==0 and moves==0 and applyCalls==0 and syncCalls==0)
        assert(state.settings[name]==old and disk['/photos/a.xmp']==before and disk['/photos/a.xmp.bak']==nil)
    end)
end
for _,name in ipairs({'ConvertToGrayscale','LensProfileEnable','AutoLateralCA','CameraProfile'}) do
    test('P8 unrelated Apply preserves all opaque/invalid mode bytes: '..name,function()
        local xml=p8Sidecar(' c:Highlights2012="0"','<c:'..name..'> bad </c:'..name..'>')
        disk['/photos/a.xmp']=xml
        local result=Apply.run(snapshot(),plan(),false)
        assert(result.count==1 and disk[result.backup]==xml)
        assert(disk[result.path]==xml:gsub('Highlights2012="0"','Highlights2012="-30"'))
        assert(Xmp.parse(disk[result.path])[name]==nil)
    end)
end
test('P8 typed edits cannot bypass curve confirmation',function()
    curveSetup('ToneCurvePV2012'); state.settings.ConvertToGrayscale=false
    local p=curvePlan('ToneCurvePV2012'); p.edits[#p.edits+1]={param='ConvertToGrayscale',value=true}
    rejects(function() Apply.run(snapshot(),p,false) end,'尚未确认')
    assert(applyCalls==0 and writes==0 and syncCalls==0)
end)
io.open,os.rename=realOpen,realRename
Base64.encode=realEncode
print(string.format('LR contracts: %d tests passed',tests))
