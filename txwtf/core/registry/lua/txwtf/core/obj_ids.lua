function txwtf.core.obj_ids(key_list)
   -- Returns a list of object ids given a key list
   local obj_data = txwtf.core.getobj(txwtf.root_id, 1)
   if obj_data == nil then
      txwtf.core.create_root_object(txwtf.default_create_time)
      obj_data = txwtf.core.getobj(txwtf.root_id, 1)
   end
   local obj = txwtf.core.zip(obj_data[1], obj_data[2])
   local prefix = txwtf.child_prefix
   local obj_id = txwtf.root_id
   local obj_ids = {obj_id}

   for i=1,txwtf.core.tablelength(key_list) do
      -- if the key at this level is an index,
      -- index this object's list if there is one
      local list_key = obj_id.."::list"
      if txwtf.core.is_index(key_list[i]) and
	 redis.call("exists", list_key) == 1 and
         redis.call("llen", list_key) > 0 then
	 
	 local idx = tonumber(key_list[i], 10)
	 obj_id = redis.call("lindex", list_key, idx)
	 if obj_id == nil or obj_id == txwtf.NIL or
	    redis.call("exists", obj_id) == 0 then
	       table.insert(obj_ids, "")
	       obj = {}
	 else
	    table.insert(obj_ids, obj_id)
	    obj_data = txwtf.core.getobj(obj_id, 1)
	    if obj_data == nil then
	       return nil
	    end
	    obj = txwtf.core.zip(obj_data[1], obj_data[2])
	 end
      else
	 -- otherwise check hash object keys
	 local obj_key = prefix..key_list[i]
	 if not txwtf.core.has_key(obj, obj_key) then
	    table.insert(obj_ids, "")
	    obj = {}
	 else
	    obj_id = obj[obj_key]
	    if redis.call("exists", obj_id) == 0 then
	       table.insert(obj_ids, "")
	       obj = {}
	    else
	       table.insert(obj_ids, obj_id)
	       obj_data = txwtf.core.getobj(obj_id, 1)
	       if obj_data == nil then
		  return nil
	       end
	       obj = txwtf.core.zip(obj_data[1], obj_data[2])
	    end
	 end
      end
   end

   return obj_ids
end
