-- Pure Lua 5.1. Patch byte spans, never reserialize the original XML tree.
local Params = require 'Params'
local Json = require 'Json'
local M = {}
local CRS = 'http://ns.adobe.com/camera-raw-settings/1.0/'
local RDF = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'
M.namespace = CRS

local function fail(message) error('XMP: ' .. message, 0) end
local function escape(value)
    return (value:gsub('&', '&amp;'):gsub('<', '&lt;'):gsub('>', '&gt;')
        :gsub('"', '&quot;'):gsub("'", '&apos;'))
end
local function unescape(value)
    local entities = { amp = '&', lt = '<', gt = '>', quot = '"', apos = "'" }
    return (value:gsub('&([^;]+);', function(name) return entities[name] or '&' .. name .. ';' end))
end
-- Decode mode text as XML, never as a guessed number or trimmed string. Keep
-- the legacy scalar decoder above unchanged. Unknown/malformed references are
-- unreadable, not literal profile names; character references decode once only.
local function modeUnescape(value, attribute)
    value = value:gsub('\r\n', '\n'):gsub('\r', '\n')
    if attribute then value = value:gsub('[\t\n]', ' ') end
    if value:find('&') then
        if value:gsub('&[^&;]+;', ''):find('&') then return nil end
        local valid = true
        value = value:gsub('&([^&;]+);', function(entity)
            local named = {amp='&', lt='<', gt='>', quot='"', apos="'"}
            if named[entity] then return named[entity] end
            local decimal, hex = entity:match('^#(%d+)$'), entity:match('^#x([%da-fA-F]+)$')
            local code = decimal and tonumber(decimal) or hex and tonumber(hex, 16)
            if not code or code ~= code or code > 1114111 or code < 32
                or (code >= 55296 and code <= 57343) or code == 65534 or code == 65535 then
                valid = false; return ''
            end
            if code < 128 then return string.char(code) end
            if code < 2048 then return string.char(192+math.floor(code/64), 128+code%64) end
            if code < 65536 then
                return string.char(224+math.floor(code/4096), 128+math.floor(code/64)%64, 128+code%64)
            end
            return string.char(240+math.floor(code/262144), 128+math.floor(code/4096)%64,
                128+math.floor(code/64)%64, 128+code%64)
        end)
        if not valid then return nil end
    end
    return value
end
local function modeValue(name, text)
    if type(text) ~= 'string' then return nil end
    local kind = Params.modesByName[name].kind
    if kind == 'boolean' then
        if text == 'True' then return true end
        if text == 'False' then return false end
    elseif kind == 'binary' then
        if text == '0' then return 0 end
        if text == '1' then return 1 end
    elseif Params.validateMode(name, text) then return text end
    return nil
end
local function expanded(name, ns, attribute)
    local prefix, localName = name:match('^([^:]+):([^:]+)$')
    if prefix then return ns[prefix], localName end
    return attribute and '' or ns[''], name
end

-- A deliberately bounded XML scanner. DTD/entities are rejected, not expanded.
-- Nodes retain their original byte offsets, including comments and whitespace.
local function scan(xml)
    if type(xml) ~= 'string' or #xml == 0 then fail('文件为空') end
    if #xml > 16 * 1024 * 1024 then fail('文件超过 16 MiB，拒绝改写') end
    local stack, nodes, roots, pos = {}, {}, 0, 1
    while pos <= #xml do
        local a = xml:find('<', pos, true)
        local text = xml:sub(pos, (a or (#xml + 1)) - 1)
        if #stack == 0 and text:gsub('\239\187\191', ''):find('%S') then
            fail('根节点外存在文本')
        end
        if not a then break end
        local b
        if xml:sub(a, a + 3) == '<!--' then
            b = xml:find('-->', a + 4, true)
            if not b then fail('注释未闭合') end
            pos = b + 3
        elseif xml:sub(a, a + 8) == '<![CDATA[' then
            if #stack == 0 then fail('根节点外存在 CDATA') end
            b = xml:find(']]>', a + 9, true)
            if not b then fail('CDATA 未闭合') end
            pos = b + 3
        elseif xml:sub(a, a + 1) == '<?' then
            b = xml:find('?>', a + 2, true)
            if not b then fail('处理指令未闭合') end
            pos = b + 2
        elseif xml:sub(a, a + 1) == '<!' then
            fail('不支持 DTD 或实体声明')
        elseif xml:sub(a, a + 1) == '</' then
            b = xml:find('>', a + 2, true)
            local name = b and xml:sub(a, b):match('^</([%w_:%.%-]+)%s*>$')
            local node = stack[#stack]
            if not node or node.name ~= name then fail('XML 标签未配对') end
            node.closeStart, node.finish = a, b
            stack[#stack] = nil
            pos = b + 1
        else
            local quote
            b = a + 1
            while b <= #xml do
                local ch = xml:sub(b, b)
                if quote then
                    if ch == quote then quote = nil end
                elseif ch == '"' or ch == "'" then quote = ch
                elseif ch == '>' then break end
                b = b + 1
            end
            if b > #xml then fail('起始标签未闭合') end
            local token = xml:sub(a, b)
            local name = token:match('^<([%a_][%w_:%.%-]*)')
            if not name then fail('非法标签名') end
            local parent = stack[#stack]
            local node = { name = name, start = a, openEnd = b, parent = parent,
                attrs = {}, children = {}, ns = {} }
            if parent then
                parent.children[#parent.children + 1] = node
                for k, v in pairs(parent.ns) do node.ns[k] = v end
            else roots = roots + 1 end
            local cursor, used = a + 1 + #name, {}
            while true do
                local whitespace = xml:sub(cursor, b):match('^%s*')
                cursor = cursor + #whitespace
                local ch = xml:sub(cursor, cursor)
                if ch == '>' then break end
                if ch == '/' and cursor == b - 1 then node.selfClosing = true; break end
                if #whitespace == 0 then fail('属性之间缺少空格') end
                local tail = xml:sub(cursor, b)
                local attrName, q = tail:match('^([%a_][%w_:%.%-]*)%s*=%s*([\'"])')
                if not attrName or used[attrName] then fail('非法或重复属性') end
                used[attrName] = true
                local prefix = tail:match('^[%a_][%w_:%.%-]*%s*=%s*[\'"]')
                local first = cursor + #prefix
                local last = xml:find(q, first, true)
                if not last or last >= b then fail('属性值未闭合') end
                local value = xml:sub(first, last - 1)
                if value:find('<', 1, true) then fail('属性含未转义字符') end
                node.attrs[#node.attrs + 1] = { name = attrName, first = first,
                    last = last - 1, value = unescape(value) }
                if attrName == 'xmlns' then node.ns[''] = unescape(value) end
                local nsName = attrName:match('^xmlns:(.+)$')
                if nsName then node.ns[nsName] = unescape(value) end
                cursor = last + 1
            end
            node.uri, node.localName = expanded(name, node.ns)
            nodes[#nodes + 1] = node
            if node.selfClosing then node.finish = b else stack[#stack + 1] = node end
            if #stack > 128 then fail('XML 嵌套过深') end
            pos = b + 1
        end
    end
    if #stack ~= 0 or roots ~= 1 then fail('XML 根节点不完整或不唯一') end
    return nodes
end

local function inspect(xml)
    local descriptions, candidates = {}, {}
    for _, node in ipairs(scan(xml)) do
        if node.uri == RDF and node.localName == 'Description' and node.parent
            and node.parent.uri == RDF and node.parent.localName == 'RDF' then
            local about, hasCrs = '', false
            for _, attr in ipairs(node.attrs) do
                local uri, name = expanded(attr.name, node.ns, true)
                if uri == RDF and name == 'about' then about = attr.value end
                if uri == CRS then hasCrs = true end
            end
            for _, child in ipairs(node.children) do
                if child.uri == CRS then hasCrs = true end
            end
            if about == '' then
                descriptions[#descriptions + 1] = node
                if hasCrs then candidates[#candidates + 1] = node end
            end
        end
    end
    if #candidates == 0 then candidates = descriptions end
    if #candidates ~= 1 then fail('找不到唯一的照片 rdf:Description，拒绝猜测写入位置') end
    local node, fields = candidates[1], {}
    local function add(name, item)
        if fields[name] then fail('重复的 crs 字段：' .. name) end
        fields[name] = item
    end
    for _, attr in ipairs(node.attrs) do
        local uri, name = expanded(attr.name, node.ns, true)
        if uri == CRS then add(name, attr) end
    end
    for _, child in ipairs(node.children) do
        if child.uri == CRS then
            local item = { complex = true }
            local mode, qualified = Params.modesByName[child.localName], false
            if mode then
                for _, attr in ipairs(child.attrs) do
                    if attr.name ~= 'xmlns' and not attr.name:match('^xmlns:') then qualified = true end
                end
            end
            if not child.selfClosing and #child.children == 0 and not qualified then
                local value = xml:sub(child.openEnd + 1, child.closeStart - 1)
                if not value:find('<', 1, true) then
                    local leading = mode and '' or value:match('^%s*')
                    local body = mode and value or value:sub(#leading + 1):gsub('%s*$', '')
                    item = { first = child.openEnd + 1 + #leading,
                        last = child.openEnd + #leading + #body, value = unescape(body) }
                end
            end
            item.node = child
            add(child.localName, item)
        end
    end
    return node, fields
end

-- Presence is independent of decodability: opaque/empty properties still conflict.
function M.fieldPresence(xml)
    local _, fields = inspect(xml)
    local present = {}
    for name in pairs(fields) do present[name] = true end
    return present
end

-- Only this strict RDF shape is a curve. Do not flatten arbitrary nested XML,
-- resources, mixed content or unknown namespaces into apparently valid points.
local function curveValue(xml, field)
    local node = field.node
    local function plain(n)
        if not n or n.selfClosing then fail('曲线节点不完整') end
        for _, attr in ipairs(n.attrs) do
            if attr.name ~= 'xmlns' and not attr.name:match('^xmlns:') then fail('曲线含不支持的属性') end
        end
    end
    local function gaps(n)
        local at = n.openEnd + 1
        for _, child in ipairs(n.children) do
            if xml:sub(at, child.start-1):find('%S') then fail('曲线含混合内容') end
            at = child.finish + 1
        end
        if xml:sub(at, n.closeStart-1):find('%S') then fail('曲线含混合内容') end
    end
    plain(node)
    if #node.children ~= 1 then fail('曲线必须含唯一 rdf:Seq') end
    gaps(node)
    local seq = node.children[1]
    plain(seq)
    if seq.uri ~= RDF or seq.localName ~= 'Seq' or #seq.children == 0 then
        fail('曲线必须为非空 rdf:Seq')
    end
    gaps(seq)
    local function number(token)
        if #token > 64 then fail('曲线数字过长') end
        local mantissa = token:match('^(.-)[eE][+-]?%d+$') or token
        if not mantissa:match('^[+-]?%d+%.?%d*$') and not mantissa:match('^[+-]?%.%d+$') then
            fail('曲线坐标不是十进制数字')
        end
        local value = tonumber(token)
        if not Params.finite(value) then fail('曲线坐标必须为有限数字') end
        return value
    end
    local value = {}
    for _, li in ipairs(seq.children) do
        plain(li)
        if li.uri ~= RDF or li.localName ~= 'li' or #li.children ~= 0 then fail('曲线必须含纯文本 rdf:li') end
        local text = xml:sub(li.openEnd+1, li.closeStart-1)
        local x, y = text:match('^%s*([^,%s]+)%s*,%s*([^,%s]+)%s*$')
        if not x then fail('曲线点必须为 x, y') end
        value[#value+1], value[#value+2] = number(x), number(y)
    end
    -- D31 read mapping preserves historical observations without write-policy
    -- filtering, just like Params.current. XML size/depth/shape guards still apply;
    -- every write target is independently subject to validateCurve.
    return Json.array(value)
end
local function curveXml(name, value, newline)
    local lines = {'<crs:' .. name .. ' xmlns:crs="' .. CRS .. '">',
        '    <rdf:Seq xmlns:rdf="' .. RDF .. '">'}
    for i = 1, #value, 2 do
        lines[#lines+1] = '     <rdf:li>' .. string.format('%.17g', value[i]):gsub(',', '.')
            .. ', ' .. string.format('%.17g', value[i+1]):gsub(',', '.') .. '</rdf:li>'
    end
    lines[#lines+1] = '    </rdf:Seq>'
    lines[#lines+1] = '   </crs:' .. name .. '>'
    return table.concat(lines, newline)
end
function M.parse(xml)
    local _, fields = inspect(xml)
    local values = {}
    for name, field in pairs(fields) do
        if Params.curvesByName[name] then values[name] = curveValue(xml, field)
        elseif Params.modesByName[name] then
            if not field.complex then
                values[name] = modeValue(name, modeUnescape(xml:sub(field.first, field.last), not field.node))
            end
        elseif not field.complex then values[name] = tonumber(field.value) or field.value end
    end
    return values
end

function M.merge(xml, edits)
    if type(edits) ~= 'table' or edits == Json.null
        or (getmetatable(edits) ~= nil and not Json.isArray(edits)) then fail('编辑列表必须为数组') end
    local count = 0
    for key, edit in next, edits do
        count = count + 1
        if count > 64 or type(key) ~= 'number' or key % 1 ~= 0 or key < 1 or key > #edits
            or type(edit) ~= 'table' or edit == Json.null or getmetatable(edit) ~= nil then
            fail('非法编辑列表或超过预算')
        end
        for name in pairs(edit) do
            if name ~= 'param' and name ~= 'value' then fail('非法编辑项字段') end
        end
    end
    if count ~= #edits then fail('稀疏编辑列表') end
    local node, fields = inspect(xml)
    local patches, additions, elements, seen = {}, {}, {}, {}
    local newline = xml:find('\r\n', 1, true) and '\r\n' or '\n'
    local effective, hasCurve, hasName = {}, false, false
    local modeTargets = {}
    for _, edit in ipairs(edits) do
        effective[#effective+1] = edit
        if Params.curvesByName[edit.param] then hasCurve = true end
        if edit.param == 'ToneCurveName2012' then hasName = true end
    end
    if hasCurve and not hasName then effective[#effective+1] = {param='ToneCurveName2012', value='Custom'} end
    for _, edit in ipairs(effective) do
        local name, value = edit.param, edit.value
        if type(name) ~= 'string' or not name:match('^[%a_][%w_]*$') or seen[name] then
            fail('非法或重复的编辑字段')
        end
        seen[name] = true
        if Params.curvesByName[name] then
            local valid, reason = Params.validateCurve(value)
            if not valid then fail(reason) end
            local field = fields[name]
            if field then
                local previous = curveValue(xml, field)
                if not Params.curveEqual(previous, value) then
                    patches[#patches+1] = {first=field.node.start, last=field.node.finish, text=curveXml(name, value, newline)}
                end
            else elements[#elements+1] = newline .. '   ' .. curveXml(name, value, newline) end
        else
            if name == 'ToneCurveName2012' and hasCurve and value ~= 'Custom' then fail('曲线写入必须派生 Custom') end
            if type(value) == 'number' then
                if value ~= value or math.abs(value) == math.huge then fail('非有限数值') end
                value = string.format('%.15g', value):gsub(',', '.')
            elseif type(value) ~= 'string' then fail('字段值必须为数字或字符串') end
            if Params.modesByName[name] then
                local target = modeValue(name, value)
                if target == nil or (type(edit.value) ~= 'string' and not Params.validateMode(name, edit.value)) then
                    fail('模式字段必须使用严格 XMP 词法：' .. name)
                end
                modeTargets[name] = {value=target, text=escape(value)}
            end
            local field = fields[name]
            if field then
                if field.complex then fail('不能将复合字段改写为标量：' .. name) end
                if modeTargets[name] then
                    -- Own the entire mode text span, including any old whitespace.
                    if xml:sub(field.first, field.last) ~= modeTargets[name].text then
                        patches[#patches + 1] = { first=field.first, last=field.last, text=modeTargets[name].text }
                    end
                elseif field.value ~= value and not (type(edit.value) == 'number'
                    and tonumber(field.value) and tonumber(field.value) == tonumber(value)) then
                    patches[#patches + 1] = { first = field.first, last = field.last, text = escape(value) }
                end
            else
                if node.ns.crs and node.ns.crs ~= CRS then fail('crs 命名空间冲突') end
                additions[#additions + 1] = newline .. '   crs:' .. name .. '="' .. escape(value) .. '"'
            end
        end
    end
    if #additions > 0 and not node.ns.crs then
        table.insert(additions, 1, newline .. '    xmlns:crs="' .. CRS .. '"')
    end
    local at = node.selfClosing and node.openEnd - 1 or node.openEnd
    if node.selfClosing and #elements > 0 then
        patches[#patches+1] = {first=at, last=node.openEnd,
            text=table.concat(additions) .. '>' .. table.concat(elements) .. newline .. '  </' .. node.name .. '>'}
    else
        if #additions > 0 then
            patches[#patches+1] = {first=at, last=at-1, text=table.concat(additions)}
        end
        if #elements > 0 then
            patches[#patches+1] = {first=node.closeStart, last=node.closeStart-1, text=table.concat(elements) .. newline .. '  '}
        end
    end
    table.sort(patches, function(a, b) return a.first > b.first end)
    for _, patch in ipairs(patches) do
        xml = xml:sub(1, patch.first - 1) .. patch.text .. xml:sub(patch.last + 1)
    end
    local verified = M.parse(xml)
    for _, edit in ipairs(effective) do
        if Params.curvesByName[edit.param] and not Params.curveEqual(verified[edit.param], edit.value) then
            fail('曲线序列化回读不一致')
        end
    end
    if next(modeTargets) then
        local _, written = inspect(xml)
        for name, target in pairs(modeTargets) do
            local field = written[name]
            if not field or field.complex or xml:sub(field.first, field.last) ~= target.text
                or not Params.valueEqual(name, verified[name], target.value) then
                fail('模式序列化词法或回读不一致：' .. name)
            end
        end
    end
    return xml
end

function M.newDocument(processVersion)
    -- Same RDF/Description attribute layout as preset-1.xmp; no preset identity,
    -- look, tone curve or copyright from the reference is copied into photos.
    local xml = '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        .. ' <rdf:RDF xmlns:rdf="' .. RDF .. '">\n'
        .. '  <rdf:Description rdf:about=""\n'
        .. '    xmlns:crs="' .. CRS .. '"\n'
        .. '   crs:HasSettings="True">\n'
        .. '  </rdf:Description>\n </rdf:RDF>\n</x:xmpmeta>\n'
    if processVersion ~= nil then
        xml = M.merge(xml, { { param = 'ProcessVersion', value = tostring(processVersion) } })
    end
    return xml
end
return M
