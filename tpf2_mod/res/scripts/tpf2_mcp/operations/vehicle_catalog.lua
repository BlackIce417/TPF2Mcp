-- On-demand shop catalog. No model scans in the simulation sampling loop.
local common = require "tpf2_mcp/collectors/common"
local M = {}
local cache
local f, seq = common.field, common.sequence_values

function M.year()
    local ok, value = pcall(function() return game.interface.getGameTime().date.year end)
    return ok and type(value)=="number" and value or nil
end

local function repository(rep)
    local result = {}
    local ok, all = pcall(function() return rep.getAll() end)
    if not ok then error("RESOURCE_ENUMERATION_UNAVAILABLE:"..tostring(all)) end
    for k,v in pairs(all) do
        local id = type(v)=="number" and v or tonumber(k)
        if id then
            local read_ok, data, name = pcall(function() return rep.get(id), rep.getName(id) end)
            if read_ok and data and type(name)=="string" then result[#result+1]={id=id,data=data,file=name} end
        end
    end
    return result
end

function M.model(id)
    local ok, data, file = pcall(function() return api.res.modelRep.get(id),api.res.modelRep.getName(id) end)
    if not ok or not data then return nil end
    local metadata=f(data,"metadata"); local rail=f(metadata,"railVehicle"); local tv=f(metadata,"transportVehicle")
    if not rail or not tv then return nil end
    local powered=false
    for _,engine in ipairs(seq(f(rail,"engines"))) do
        if (f(engine,"power") or 0)>0 or (f(engine,"tractiveEffort") or 0)>0 then powered=true end
    end
    local availability=f(metadata,"availability")
    return {model_id=id,model_file=file,name=f(f(metadata,"description"),"name") or file,
        powered=powered,kind=powered and "locomotive" or "wagon",top_speed_mps=f(rail,"topSpeed"),
        multiple_unit_only=f(tv,"multipleUnitOnly")==true,compartments=#seq(f(tv,"compartmentsList") or f(tv,"compartments")),
        year_from=f(availability,"yearFrom") or 0,year_to=f(availability,"yearTo") or 0,
        raw_price=f(f(metadata,"cost"),"price"),price_status="ENGINE_CALCULATED_ON_COMMAND"}
end

function M.all(refresh)
    if cache and not refresh then return cache end
    local entries,by_file={},{}
    for _,item in ipairs(repository(api.res.modelRep)) do
        local info=M.model(item.id)
        if info then
            info.resource_key="model:"..info.model_file
            info.parts={{model_id=item.id,reversed=false}}
            by_file[item.file]=info;entries[#entries+1]=info
        end
    end
    local mu_ok, mu_entries=pcall(repository,api.res.multipleUnitRep)
    if not mu_ok then error("MULTIPLE_UNIT_CATALOG_UNAVAILABLE:"..tostring(mu_entries)) end
    for _,item in ipairs(mu_entries) do
        local parts,valid,powered={},true,false
        local start_year,end_year=0,0
        for _,part in ipairs(seq(f(item.data,"vehicles"))) do
            local info=by_file[f(part,"name")]
            if not info then valid=false;break end
            parts[#parts+1]={model_id=info.model_id,reversed=f(part,"forward")==false}
            powered=powered or info.powered
            start_year=math.max(start_year,info.year_from)
            if info.year_to>0 then end_year=end_year==0 and info.year_to or math.min(end_year,info.year_to) end
        end
        if valid and #parts>0 then entries[#entries+1]={resource_key="multiple_unit:"..item.file,
            name=f(item.data,"name") or item.file,kind="multiple_unit",parts=parts,powered=powered,
            year_from=start_year,year_to=end_year,price_status="ENGINE_CALCULATED_ON_COMMAND"} end
    end
    table.sort(entries,function(a,b) return a.resource_key<b.resource_key end)
    cache=entries;return entries
end

function M.available(item)
    local year=M.year()
    if not year then return nil end
    return (item.year_from==0 or year>=item.year_from) and (item.year_to==0 or year<=item.year_to)
end

function M.reset() cache=nil end

function M.select(key)
    for _,item in ipairs(M.all(false)) do
        if item.resource_key==key then
            if item.multiple_unit_only then return nil,"SELECT_COMPLETE_MULTIPLE_UNIT" end
            if M.available(item)~=true then return nil,"MODEL_NOT_AVAILABLE_IN_CURRENT_YEAR" end
            return item
        end
    end
    return nil,"SHOP_RESOURCE_NOT_FOUND"
end

function M.read(p)
    local all=M.all(p.refresh==true);local matches={}
    for _,item in ipairs(all) do
        local available=M.available(item)
        if (not p.kind or item.kind==p.kind) and (p.include_unavailable or available==true)
            and (not p.query or string.find(string.lower(item.name.." "..item.resource_key),string.lower(p.query),1,true)) then
            local row={};for k,v in pairs(item) do row[k]=v end
            row.available=available;row.selectable=available==true and not item.multiple_unit_only
            matches[#matches+1]=row
        end
    end
    local rows={};local offset=p.offset or 0;local limit=p.limit or 40
    for i=offset+1,math.min(#matches,offset+limit) do rows[#rows+1]=matches[i] end
    return {items=rows,total=#matches,offset=offset,limit=limit,game_year=M.year(),
        price_note="raw_price=-1 means automatic pricing, not a free vehicle. Engine books purchase/replacement costs."}
end
return M
