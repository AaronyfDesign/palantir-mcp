-- Strict, dependency-free JSON for Lua 5.1. Containers are limited to 128 levels.
-- Empty plain tables are objects; use Json.array() for an empty array.
-- Nonempty plain sequences also encode as arrays. Decoded arrays are always tagged.
local Json = {}
local MAX_DEPTH = 128
local arrayMetatable = {}
local null = setmetatable({}, {
    __tostring = function() return 'null' end,
    __newindex = function() error('JSON: null is immutable', 0) end,
    __metatable = 'Json.null',
})
Json.null = null

local function fail(message)
    error('JSON: ' .. message, 0)
end

local function arrayLength(value)
    local count, largest = 0, 0
    for key in next, value do
        if type(key) ~= 'number' or key < 1 or key % 1 ~= 0 then
            fail('array keys must be positive integer indices')
        end
        count = count + 1
        if key > largest then largest = key end
    end
    if largest ~= count then fail('sparse arrays are not supported; use Json.null for holes') end
    return count
end

function Json.isArray(value)
    return type(value) == 'table' and getmetatable(value) == arrayMetatable
end

function Json.array(value)
    if value == nil then value = {} end
    if type(value) ~= 'table' or value == null then fail('array expects a table or nil') end
    local mt = getmetatable(value)
    if mt ~= nil and mt ~= arrayMetatable then fail('array cannot replace an existing metatable') end
    arrayLength(value)
    return setmetatable(value, arrayMetatable)
end

-- Return the length of one valid UTF-8 scalar, excluding overlong encodings,
-- surrogate code points, lone continuation bytes and values above U+10FFFF.
local function utf8Width(text, pos)
    local a, b, c, d = text:byte(pos, pos + 3)
    local function continuation(v) return v and v >= 128 and v <= 191 end
    if a >= 194 and a <= 223 and continuation(b) then return 2 end
    if a >= 224 and a <= 239 and continuation(b) and continuation(c)
        and (a ~= 224 or b >= 160) and (a ~= 237 or b <= 159) then
        return 3
    end
    if a >= 240 and a <= 244 and continuation(b) and continuation(c) and continuation(d)
        and (a ~= 240 or b >= 144) and (a ~= 244 or b <= 143) then
        return 4
    end
end

local function codepointUtf8(value)
    local char, floor = string.char, math.floor
    if value < 128 then return char(value) end
    if value < 2048 then return char(192 + floor(value / 64), 128 + value % 64) end
    if value < 65536 then
        return char(224 + floor(value / 4096), 128 + floor(value / 64) % 64, 128 + value % 64)
    end
    return char(240 + floor(value / 262144), 128 + floor(value / 4096) % 64,
        128 + floor(value / 64) % 64, 128 + value % 64)
end

local encodedEscapes = {
    [8] = '\\b', [9] = '\\t', [10] = '\\n', [12] = '\\f', [13] = '\\r',
    [34] = '\\"', [92] = '\\\\',
}

local function quote(text)
    local parts, start, pos = {'"'}, 1, 1
    while pos <= #text do
        local byte = text:byte(pos)
        local escaped = encodedEscapes[byte]
        if byte < 32 or escaped then
            parts[#parts + 1] = text:sub(start, pos - 1)
            parts[#parts + 1] = escaped or string.format('\\u%04x', byte)
            pos = pos + 1
            start = pos
        elseif byte >= 128 then
            local width = utf8Width(text, pos)
            if not width then fail('invalid UTF-8 in string at byte ' .. pos) end
            pos = pos + width
        else
            pos = pos + 1
        end
    end
    parts[#parts + 1] = text:sub(start)
    parts[#parts + 1] = '"'
    return table.concat(parts)
end

local function finite(value)
    return value == value and value ~= math.huge and value ~= -math.huge
end

-- Lua's strtod/printf use the process locale; JSON always uses a decimal point.
local function decimalSeparator()
    return string.format('%.1f', 0.5):sub(2, -2)
end

function Json.encode(value)
    local active, decimal = {}, decimalSeparator()
    local encodeValue
    encodeValue = function(item, depth)
        if item == null then return 'null' end
        local kind = type(item)
        if kind == 'string' then return quote(item) end
        if kind == 'boolean' then return item and 'true' or 'false' end
        if kind == 'number' then
            if not finite(item) then fail('cannot encode a non-finite number') end
            local text = string.format('%.17g', item)
            if decimal ~= '.' then
                local first, last = text:find(decimal, 1, true)
                if first then text = text:sub(1, first - 1) .. '.' .. text:sub(last + 1) end
            end
            return text
        end
        if kind ~= 'table' then fail('unsupported value type: ' .. kind .. '; use Json.null for null') end
        if depth >= MAX_DEPTH then fail('maximum nesting depth of ' .. MAX_DEPTH .. ' exceeded') end
        if active[item] then fail('cyclic table cannot be encoded') end
        local mt = getmetatable(item)
        if mt ~= nil and mt ~= arrayMetatable then fail('unsupported table metatable') end
        active[item] = true
        local sequence = mt == arrayMetatable
        for key in next, item do
            if type(key) == 'number' then sequence = true end
        end
        local parts = {}
        if sequence then
            local length = arrayLength(item)
            for i = 1, length do parts[i] = encodeValue(rawget(item, i), depth + 1) end
            active[item] = nil
            return '[' .. table.concat(parts, ',') .. ']'
        end
        local keys = {}
        for key in next, item do
            if type(key) ~= 'string' then fail('object keys must be strings') end
            keys[#keys + 1] = key
        end
        table.sort(keys)
        for i, key in ipairs(keys) do
            parts[i] = quote(key) .. ':' .. encodeValue(rawget(item, key), depth + 1)
        end
        active[item] = nil
        return '{' .. table.concat(parts, ',') .. '}'
    end
    return encodeValue(value, 0)
end

local decodedEscapes = {
    ['"'] = '"', ['\\'] = '\\', ['/'] = '/', b = '\b', f = '\f', n = '\n', r = '\r', t = '\t',
}

function Json.decode(text)
    if type(text) ~= 'string' then fail('decode expects a string') end
    local pos, length, decimal = 1, #text, decimalSeparator()
    local function invalid(message, at)
        fail(message .. ' at byte ' .. (at or pos))
    end
    local function whitespace()
        while pos <= length do
            local byte = text:byte(pos)
            if byte ~= 32 and byte ~= 9 and byte ~= 10 and byte ~= 13 then break end
            pos = pos + 1
        end
    end
    local function hex4(at)
        local digits = text:sub(at, at + 3)
        if #digits ~= 4 or digits:find('[^0-9a-fA-F]') then invalid('invalid Unicode escape', at) end
        return tonumber(digits, 16)
    end
    local function parseString()
        pos = pos + 1 -- opening quote
        local parts, start = {}, pos
        while pos <= length do
            local byte = text:byte(pos)
            if byte == 34 then
                parts[#parts + 1] = text:sub(start, pos - 1)
                pos = pos + 1
                return table.concat(parts)
            elseif byte == 92 then
                parts[#parts + 1] = text:sub(start, pos - 1)
                local escape = text:sub(pos + 1, pos + 1)
                if escape == 'u' then
                    local at = pos
                    local value = hex4(pos + 2)
                    pos = pos + 6
                    if value >= 55296 and value <= 56319 then
                        if text:sub(pos, pos + 1) ~= '\\u' then invalid('missing low surrogate', at) end
                        local low = hex4(pos + 2)
                        if low < 56320 or low > 57343 then invalid('invalid low surrogate', pos) end
                        value = 65536 + (value - 55296) * 1024 + low - 56320
                        pos = pos + 6
                    elseif value >= 56320 and value <= 57343 then
                        invalid('unpaired low surrogate', at)
                    end
                    parts[#parts + 1] = codepointUtf8(value)
                else
                    local decoded = decodedEscapes[escape]
                    if not decoded then invalid('invalid string escape') end
                    parts[#parts + 1] = decoded
                    pos = pos + 2
                end
                start = pos
            elseif byte < 32 then
                invalid('unescaped control character')
            elseif byte >= 128 then
                local width = utf8Width(text, pos)
                if not width then invalid('invalid UTF-8') end
                pos = pos + width
            else
                pos = pos + 1
            end
        end
        invalid('unterminated string')
    end
    local function digit(byte) return byte and byte >= 48 and byte <= 57 end
    local function parseNumber()
        local start = pos
        if text:byte(pos) == 45 then pos = pos + 1 end
        local byte = text:byte(pos)
        if byte == 48 then
            pos = pos + 1
            if digit(text:byte(pos)) then invalid('leading zero in number') end
        elseif byte and byte >= 49 and byte <= 57 then
            repeat pos = pos + 1 until not digit(text:byte(pos))
        else
            invalid('expected digit in number')
        end
        if text:byte(pos) == 46 then
            pos = pos + 1
            if not digit(text:byte(pos)) then invalid('expected fractional digit') end
            repeat pos = pos + 1 until not digit(text:byte(pos))
        end
        byte = text:byte(pos)
        if byte == 69 or byte == 101 then
            pos = pos + 1
            byte = text:byte(pos)
            if byte == 43 or byte == 45 then pos = pos + 1 end
            if not digit(text:byte(pos)) then invalid('expected exponent digit') end
            repeat pos = pos + 1 until not digit(text:byte(pos))
        end
        local token = text:sub(start, pos - 1)
        local value = tonumber(token)
        if not value and decimal ~= '.' then
            value = tonumber((token:gsub('%.', function() return decimal end)))
        end
        if not value or not finite(value) then invalid('number overflow or non-finite number', start) end
        return value
    end
    local parseValue
    local function parseArray(depth)
        pos = pos + 1
        whitespace()
        local result = setmetatable({}, arrayMetatable)
        if text:sub(pos, pos) == ']' then pos = pos + 1; return result end
        local index = 1
        while true do
            result[index] = parseValue(depth)
            index = index + 1
            whitespace()
            local ch = text:sub(pos, pos)
            if ch == ']' then pos = pos + 1; return result end
            if ch ~= ',' then invalid('expected comma or closing bracket') end
            pos = pos + 1
            whitespace()
        end
    end
    local function parseObject(depth)
        pos = pos + 1
        whitespace()
        local result = {}
        if text:sub(pos, pos) == '}' then pos = pos + 1; return result end
        while true do
            if text:sub(pos, pos) ~= '"' then invalid('expected quoted object key') end
            local at = pos
            local key = parseString()
            if rawget(result, key) ~= nil then invalid('duplicate object key', at) end
            whitespace()
            if text:sub(pos, pos) ~= ':' then invalid('expected colon after object key') end
            pos = pos + 1
            result[key] = parseValue(depth)
            whitespace()
            local ch = text:sub(pos, pos)
            if ch == '}' then pos = pos + 1; return result end
            if ch ~= ',' then invalid('expected comma or closing brace') end
            pos = pos + 1
            whitespace()
        end
    end
    parseValue = function(depth)
        whitespace()
        local ch = text:sub(pos, pos)
        if ch == '"' then return parseString() end
        if ch == '[' or ch == '{' then
            if depth >= MAX_DEPTH then invalid('maximum nesting depth of ' .. MAX_DEPTH .. ' exceeded') end
            if ch == '[' then return parseArray(depth + 1) end
            return parseObject(depth + 1)
        end
        if ch == '-' or digit(text:byte(pos)) then return parseNumber() end
        if text:sub(pos, pos + 3) == 'true' then pos = pos + 4; return true end
        if text:sub(pos, pos + 4) == 'false' then pos = pos + 5; return false end
        if text:sub(pos, pos + 3) == 'null' then pos = pos + 4; return null end
        invalid('expected JSON value')
    end
    local result = parseValue(0)
    whitespace()
    if pos <= length then invalid('trailing data after JSON value') end
    return result
end

return Json
