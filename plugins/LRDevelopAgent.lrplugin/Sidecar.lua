-- File operations run only within Runtime's task/context. No shell commands.
local Files = import 'LrFileUtils'
local Paths = import 'LrPathUtils'
local Date = import 'LrDate'
local Tasks = import 'LrTasks'
local M = {}
local sequence = 0
local function fail(message) error(message, 0) end
local function unique(path)
    local candidate
    repeat
        sequence = sequence + 1
        candidate = path .. string.format('.lr-agent-%.0f-%d.tmp', Date.currentTime() * 1000, sequence)
    until not Files.exists(candidate)
    return candidate
end
function M.path(photoPath, fileFormat)
    local parent, leaf = Paths.parent(photoPath), Paths.leafName(photoPath)
    local stem = leaf:match('^(.*)%.[^%.]+$') or leaf
    -- Rendered formats and DNG normally embed metadata. Keep their extension
    -- in our sidecar name so a RAW+JPEG pair cannot overwrite one shared XMP.
    if fileFormat and fileFormat:upper() ~= 'RAW' then stem = leaf end
    local lower, upper = Paths.child(parent, stem .. '.xmp'), Paths.child(parent, stem .. '.XMP')
    -- Windows is case-insensitive; avoid treating one file as two candidates.
    if not WIN_ENV and Files.directoryEntries then
        local count = 0
        for entry in Files.directoryEntries(parent) do
            local name = Paths.leafName(entry)
            if name == stem .. '.xmp' or name == stem .. '.XMP' then count = count + 1 end
        end
        if count > 1 then fail('同时存在 .xmp 与 .XMP 边车，无法确定目标，未执行。') end
    end
    if Files.exists(lower) then return lower end
    if Files.exists(upper) then return upper end
    return lower
end
function M.read(path)
    local exists = Files.exists(path)
    if not exists then return nil end
    if exists ~= 'file' then fail('边车路径不是普通文件：' .. path) end
    local file = io.open(path, 'rb')
    if not file then fail('无法读取边车：' .. path) end
    local bytes = file:read(16 * 1024 * 1024 + 1)
    local closed = file:close()
    if not bytes or not closed then fail('读取或关闭边车失败：' .. path) end
    if #bytes > 16 * 1024 * 1024 then fail('边车超过 16 MiB，未执行。') end
    return bytes
end
local function write(path, bytes)
    if Files.exists(path) then fail('临时文件已存在，未覆盖：' .. path) end
    local file = io.open(path, 'wb')
    if not file then fail('不能在照片旁写文件，请检查磁盘、只读属性和目录权限。') end
    local wrote = file:write(bytes)
    local closed = file:close()
    if not wrote or not closed then fail('写入文件失败，可能磁盘已满：' .. path) end
    if M.read(path) ~= bytes then fail('文件写后校验失败：' .. path) end
end
local function move(source, destination)
    if not Files.move(source, destination) then fail('移动文件失败：' .. destination) end
end
function M.prepare(path, original, updated, atomic)
    -- These SDK primitives are required even on POSIX: backups and cleanup must
    -- not bypass the host file API. Reject before staging or any SDK photo write.
    if type(Files.exists) ~= 'function' or type(Files.move) ~= 'function'
        or type(Files.delete) ~= 'function' then
        fail('当前宿主缺少边车所需的 LrFileUtils.exists/move/delete，未执行。')
    end
    local tx = {path=path, original=original, updated=updated, atomic=atomic, staged=unique(path)}
    local ok, err = Tasks.pcall(function()
        if M.read(path) ~= original then fail('边车已被其他程序修改，请重新分析。') end
        write(tx.staged, updated)
        if original then
            tx.backupStage = unique(path .. '.bak')
            write(tx.backupStage, original)
            local backup = path .. '.bak'
            local replacing = Files.exists(backup) ~= nil
            if replacing then
                if Files.exists(backup) ~= 'file' or not Files.delete(backup) then
                    fail('更新已有 .xmp.bak 备份失败，未执行。')
                end
            end
            if not Files.move(tx.backupStage, backup) then
                fail(replacing and '更新已有 .xmp.bak 备份失败，未执行。'
                    or '首次创建 .xmp.bak 备份失败，未执行。')
            end
            tx.backupStage = nil
            if M.read(backup) ~= original then fail('边车备份校验失败，未执行。') end
        end
    end)
    if not ok then M.discard(tx); fail(err) end
    return tx
end
function M.discard(tx)
    local success = true
    for _, key in ipairs({'staged', 'backupStage'}) do
        if tx[key] then
            local ok, result = Tasks.pcall(function()
                if Files.exists(tx[key]) then return Files.delete(tx[key]) end
                return true
            end)
            if not ok or not result then success = false end
        end
    end
    return success
end
local function restorePrevious(tx, old, observed)
    if not old then return '' end
    if not Files.exists(old) then
        if Files.exists(tx.path) then return ' 原边车仍保留：' .. tx.path end
        return ' 原边车位置待核对；写前备份：' .. tx.path .. '.bak'
    end
    if Files.exists(tx.path) then
        return ' 目标边车已存在，未覆盖；原边车恢复副本：' .. old
    end
    local expected = observed == nil and tx.original or observed
    local ok, err = Tasks.pcall(function()
        move(old, tx.path)
        if M.read(tx.path) ~= expected then fail('原边车恢复后校验失败。') end
    end)
    if ok then return ' 原边车已从 ' .. old .. ' 恢复至：' .. tx.path end
    local recovery = Files.exists(old) and old or tx.path .. '.bak'
    return ' 原边车自动恢复未完成：' .. tostring(err) .. '；恢复文件：' .. recovery
end
function M.commit(tx)
    if M.read(tx.path) ~= tx.original then
        fail('边车在分析/应用期间被修改，未覆盖。请关闭 Lightroom 自动写入 XMP 后重试。')
    end
    if M.read(tx.staged) ~= tx.updated then fail('暂存边车已改变，未替换。') end
    if tx.atomic and not WIN_ENV and type(os) == 'table' and type(os.rename) == 'function' then
        -- No shell, no removal of the live file, and no replay after an uncertain
        -- rename. .bak was independently verified before any SDK write.
        if not os.rename(tx.staged, tx.path) then fail('原子替换边车失败，原边车与备份保留。') end
        tx.staged = nil
        if M.read(tx.path) ~= tx.updated then fail('边车写后校验失败，可能存在并发写入。') end
        return nil
    end
    -- Lightroom's sandbox need not expose os.rename. SDK move cannot overwrite,
    -- so protect the old file under a private name during the recoverable,
    -- non-atomic replacement; .bak remains intact throughout.
    local old = tx.original and unique(tx.path .. '.previous') or nil
    if old then
        local observed
        local ok, err = Tasks.pcall(function()
            move(tx.path, old)
            observed = M.read(old)
            if observed ~= tx.original then
                fail('边车发生并发修改，已停止替换。')
            end
        end)
        if not ok then fail(tostring(err) .. restorePrevious(tx, old, observed)) end
    end
    local ok, err = Tasks.pcall(function()
        move(tx.staged, tx.path)
        tx.staged = nil
        if M.read(tx.path) ~= tx.updated then fail('边车写后校验失败，可能存在并发写入。') end
    end)
    if not ok then fail(tostring(err) .. restorePrevious(tx, old)) end
    if old then
        local cleaned, deleted = Tasks.pcall(function() return Files.delete(old) end)
        if not cleaned or not deleted then
            return '边车已同步；旧文件临时副本未能清理：' .. old
        end
    end
    return nil
end
return M
