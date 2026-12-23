-- RFC 4648 base64, using only Lua 5.1 arithmetic and byte strings.
local Base64 = {}
local alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
local chars = {}
for i = 0, 63 do chars[i] = alphabet:sub(i + 1, i + 1) end

function Base64.encode(bytes)
    if type(bytes) ~= 'string' then error('Base64: encode expects a byte string', 0) end
    local result, floor = {}, math.floor
    for pos = 1, #bytes, 3 do
        local a, b, c = bytes:byte(pos, pos + 2)
        local second, third = b or 0, c or 0
        result[#result + 1] = chars[floor(a / 4)]
            .. chars[(a % 4) * 16 + floor(second / 16)]
            .. (b and chars[(second % 16) * 4 + floor(third / 64)] or '=')
            .. (c and chars[third % 64] or '=')
    end
    return table.concat(result)
end

return Base64
