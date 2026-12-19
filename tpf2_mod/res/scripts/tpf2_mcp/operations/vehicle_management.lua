-- Vehicle management commands run on the simulation Lua thread only.
local common=require "tpf2_mcp/collectors/common"
local consist=require "tpf2_mcp/operations/train_consist"
local shop=require "tpf2_mcp/operations/vehicle_catalog"
local M={}
local records={}
local count=0
local f,seq=common.field,common.sequence_values
local component=consist.component
local function int(v) return type(v)=="number" and v>=0 and v%1==0 and v<=2147483647 end
local function owned(id)
    return common.entity_id(f(component(id,"PLAYER_OWNED"),"player"))==api.engine.util.getPlayer()
end
local function require_owned(id)
    if not int(id) or not owned(id) then error("ENTITY_NOT_OWNED_BY_CURRENT_PLAYER") end
end
local function depot(id)
    require_owned(id)
    if f(component(id,"VEHICLE_DEPOT"),"carrier")~=1 then error("RAIL_DEPOT_NOT_FOUND") end
end
local function train(id,p)
    require_owned(id)
    local before,err=consist.read(id);if not before then error(err) end
    if before.signature~=p.expected_signature or before.display_name~=p.expected_display_name
        or before.line_id~=p.expected_line_id then error("CONSIST_PRECONDITION_CHANGED") end
    return before
end
local function fresh_part(id,reversed)
    local info=assert(shop.model(id),"RAIL_MODEL_NOT_FOUND")
    local p=api.type.VehiclePart.new()
    p.modelId=id;p.reversed=reversed
    -- TPF2 requires 0-based valid loadConfig indices (`loadConfig[i] >= 0`) and
    -- `autoLoadConfig.size() == loadConfig.size()` (1 = automatic load config).
    local loads,auto_loads={},{}
    for i=1,info.compartments do
        loads[i]=0
        auto_loads[i]=1
    end
    consist.assign_seq(p,"loadConfig",loads)
    local v=api.type.TransportVehiclePart.new();v.part=p
    consist.assign_seq(v,"autoLoadConfig",auto_loads)
    -- New parts use constructor defaults; never copy the donor's age/condition.
    return v
end
local function selected(p)
    local item,err=shop.select(p.resource_key);if not item then error(err) end
    local parts={}
    for _,v in ipairs(item.parts) do parts[#parts+1]=fresh_part(v.model_id,p.reversed==true and not v.reversed or (p.reversed~=true and v.reversed)) end
    if p.reversed==true then
        local reversed={};for i=#parts,1,-1 do reversed[#reversed+1]=parts[i] end;parts=reversed
    end
    return parts
end
local function build(p,before)
    local old={};local original_groups={}
    if before then
        old=seq(f(f(component(before.vehicle_id,"TRANSPORT_VEHICLE"),"transportVehicleConfig"),"vehicles"))
        original_groups=before.vehicle_groups
    end
    local entries,groups={},{}
    local items=p.units
    if type(items)~="table" or #items<1 or #items>512 then error("INVALID_UNITS") end
    local used={}
    for _,item in ipairs(items) do
        if type(item)~="table" then error("INVALID_UNIT") end
        if item.existing_group_index~=nil then
            local g=item.existing_group_index
            if not int(g) or not original_groups[g+1] or used[g] then error("INVALID_EXISTING_GROUP") end
            used[g]=true;local start=1;for i=1,g do start=start+original_groups[i] end
            local group={}
            for i=start,start+original_groups[g+1]-1 do group[#group+1]=consist.clone_part(old[i]) end
            if item.reversed==true then
                local flipped={}
                for i=#group,1,-1 do group[i].part.reversed=not group[i].part.reversed;flipped[#flipped+1]=group[i] end
                group=flipped
            end
            for _,v in ipairs(group) do entries[#entries+1]=v end
            groups[#groups+1]=#group
        else
            local group=selected(item)
            for _,v in ipairs(group) do entries[#entries+1]=v end
            groups[#groups+1]=#group
        end
        if #entries>512 then error("CONSIST_TOO_LONG") end
    end
    return consist.config(entries,groups)
end
local function copy_for_purchase(id)
    local v=component(id,"TRANSPORT_VEHICLE");local entries={}
    for _,entry in ipairs(seq(f(f(v,"transportVehicleConfig"),"vehicles"))) do
        local p=f(entry,"part");local new=fresh_part(f(p,"modelId"),f(p,"reversed"))
        -- Clone obeys shop availability, even if the old train is obsolete.
        local info=assert(shop.model(new.part.modelId))
        if shop.available(info)~=true then error("SOURCE_MODEL_NO_LONGER_AVAILABLE") end
        for _,k in ipairs({"color","logo"}) do local value=f(p,k);if value~=nil then new.part[k]=value end end
        local lc=f(p,"loadConfig")
        if lc~=nil then
            local lc_vals=seq(lc)
            consist.assign_seq(new.part,"loadConfig",lc_vals)
            local alc=f(entry,"autoLoadConfig")
            local alc_vals=alc~=nil and seq(alc) or {}
            if #alc_vals~=#lc_vals then
                alc_vals={};for i=1,#lc_vals do alc_vals[i]=1 end
            end
            consist.assign_seq(new,"autoLoadConfig",alc_vals)
        end
        entries[#entries+1]=new
    end
    local before=assert(consist.read(id))
    return consist.config(entries,before.vehicle_groups)
end

local function prepare(op,id,p)
    local before
    if op~="BUY_TRAIN" then before=train(id,p) end
    local config,cmd
    if op=="ADD_TRAIN_UNIT" or op=="REMOVE_TRAIN_UNIT" then
        if not before.can_edit then error("TRAIN_MUST_BE_STOPPED") end
        local index=p.group_index
        if not int(index) then error("INVALID_GROUP_INDEX") end
        local n=#before.vehicle_groups
        if index>n or (op=="REMOVE_TRAIN_UNIT" and index>=n) then error("GROUP_NOT_FOUND") end
        local units={}
        for i=0,n do
            if op=="ADD_TRAIN_UNIT" and i==index then units[#units+1]={resource_key=p.resource_key,reversed=p.reversed} end
            if i<n and not(op=="REMOVE_TRAIN_UNIT" and i==index) then units[#units+1]={existing_group_index=i} end
        end
        config=build({units=units},before)
    elseif op=="EDIT_TRAIN_CONSIST" or op=="REPLACE_TRAIN" then
        if not before.can_edit then error("TRAIN_MUST_BE_STOPPED") end
        if op=="REPLACE_TRAIN" then
            for _,item in ipairs(p.units or {}) do if item.existing_group_index~=nil then error("REPLACEMENT_REQUIRES_NEW_SHOP_UNITS") end end
        end
        config=build(p,before)
    elseif op=="BUY_TRAIN" or op=="CLONE_TRAIN" then
        depot(p.depot_id)
        config=op=="BUY_TRAIN" and build(p,nil) or copy_for_purchase(id)
    elseif op=="ASSIGN_TRAIN_TO_LINE" then
        require_owned(p.line_id)
        local line=component(p.line_id,"LINE");local stops=seq(f(line,"stops"))
        if not int(p.stop_index) or not stops[p.stop_index+1] then error("LINE_STOP_NOT_FOUND") end
        local rail=false
        local modes=seq(f(f(line,"vehicleInfo"),"transportModes"))
        if #modes>=9 then
            local m8,m9=modes[8],modes[9]
            if m8==true or m9==true or (type(m8)=="number" and m8>0) or (type(m9)=="number" and m9>0) then rail=true end
        else
            for _,mode in ipairs(modes) do
                if mode==7 or mode==8 then rail=true end
            end
        end
        if not rail then error("LINE_NOT_RAIL_OR_MODES_UNREADABLE") end
        cmd=api.cmd.make.setLine(id,p.line_id,p.stop_index)
    elseif op=="SEND_TRAIN_TO_DEPOT" then
        if type(p.sell_on_arrival)~="boolean" then error("INVALID_SELL_ON_ARRIVAL") end
        cmd=api.cmd.make.sendToDepot(id,p.sell_on_arrival)
    elseif op=="SELL_TRAIN" then
        cmd=api.cmd.make.sellVehicle(id)
    else error("UNSUPPORTED_VEHICLE_OPERATION") end
    if config then
        if op=="BUY_TRAIN" or op=="CLONE_TRAIN" then cmd=api.cmd.make.buyVehicle(api.engine.util.getPlayer(),p.depot_id,config)
        else cmd=api.cmd.make.replaceVehicle(id,config) end
    end
    assert(cmd,"COMMAND_CONSTRUCTION_FAILED")
    local shape=config and assert(consist.structure(config)) or nil
    return cmd,{before=before,after_config=shape,after_signature=shape and consist.digest(shape) or nil,
        price_status="ENGINE_CALCULATED_ON_COMMAND",depot_id=p.depot_id,
        note="Preview constructs but does not send the engine command. Funds, reachability and platform fit remain engine checks."}
end

M.operations={ADD_TRAIN_UNIT=true,REMOVE_TRAIN_UNIT=true,EDIT_TRAIN_CONSIST=true,REPLACE_TRAIN=true,
    BUY_TRAIN=true,CLONE_TRAIN=true,SEND_TRAIN_TO_DEPOT=true,SELL_TRAIN=true,ASSIGN_TRAIN_TO_LINE=true}

function M.reset_session() records={};count=0;shop.reset() end

function M.read(p)
    if p.section=="catalog" then return shop.read(p) end
    if p.section=="consist" then
        local value,err=consist.read(p.vehicle_id);if not value then error(err) end
        value.owned=owned(p.vehicle_id);return value
    end
    if p.section=="depots" then
        local items,errors={},{}
        local ok,err=common.safe_for_each_entity("VEHICLE_DEPOT",function(id)
            if f(component(id,"VEHICLE_DEPOT"),"carrier")==1 and owned(id) then
                items[#items+1]={depot_id=common.entity_id(id),name=common.name_from_component(component(id,"NAME")),carrier=1}
            end
        end,errors)
        if not ok or #errors>0 then error("DEPOT_ENUMERATION_FAILED:"..tostring(err)) end
        table.sort(items,function(a,b)return a.depot_id<b.depot_id end)
        return {items=items}
    end
    if p.section=="preview" then local _,value=prepare(p.operation_type,p.vehicle_id,p.parameters);return value end
    if p.section=="operation" then
        local record=records[p.operation_id];if not record then error("OPERATION_NOT_FOUND_IN_CURRENT_RUNTIME") end
        local after
        if record.status=="ENGINE_CONFIRMED" then
            local id=record.result_vehicle_id or record.vehicle_id
            after=consist.read(id)
            if record.operation_type=="SELL_TRAIN" then
                if component(id,"TRANSPORT_VEHICLE")==nil then record.status="POSTCONDITION_VERIFIED" end
            elseif record.expected_signature and after and after.signature==record.expected_signature then
                record.status="POSTCONDITION_VERIFIED"
            elseif record.operation_type=="ASSIGN_TRAIN_TO_LINE" and after and after.line_id==record.line_id then
                record.status="POSTCONDITION_VERIFIED"
            end
        end
        local result={};for k,v in pairs(record) do result[k]=v end
        -- Do not retain large per-car observations in every historical receipt.
        if after==nil and record.status=="POSTCONDITION_VERIFIED" and record.operation_type~="SELL_TRAIN" then
            after=consist.read(record.result_vehicle_id or record.vehicle_id)
        end
        result.observed_after=after
        result.verification_is_historical=record.status=="POSTCONDITION_VERIFIED"
        return result
    end
    error("UNKNOWN_VEHICLE_MANAGEMENT_SECTION")
end

function M.dispatch(command)
    local existing=records[command.operation_id]
    if existing then return true,existing end
    -- Keep deduplication entries until the save session ends; fail closed if full.
    if count>=4096 then return false,{code="VEHICLE_COMMAND_HISTORY_FULL",engine_command_sent=false} end
    local p=command.parameters or {};local id=(command.target or {}).vehicle_id
    local ok,engine_cmd,preview=pcall(prepare,command.operation_type,id,p)
    if not ok then return false,{code="VEHICLE_PRECONDITION_FAILED",message=tostring(engine_cmd),engine_command_sent=false} end
    local record={operation_id=command.operation_id,operation_type=command.operation_type,vehicle_id=id,
        expected_signature=preview.after_signature,line_id=p.line_id,status="SUBMITTED",accepted=true,engine_command_sent=true}
    records[command.operation_id]=record;count=count+1
    local sent,err=pcall(api.cmd.sendCommand,engine_cmd,function(result,success)
        record.status=success==true and "ENGINE_CONFIRMED" or "ENGINE_REJECTED"
        record.engine_success=success==true
        local entity=common.entity_id(f(result,"resultVehicleEntity"))
        if type(entity)=="number" and entity>=0 then record.result_vehicle_id=entity end
        if success==true and (command.operation_type=="BUY_TRAIN" or command.operation_type=="CLONE_TRAIN") and not record.result_vehicle_id then
            record.status="ENGINE_CONFIRMED_ENTITY_UNKNOWN"
        end
    end)
    if not sent then record.status="OUTCOME_UNKNOWN";record.message=tostring(err) end
    return true,record
end
return M
