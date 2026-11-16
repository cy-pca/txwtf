function txwtf.core.obj_child_keys(obj_id)
   -- return all child keys. If this object has a list, this
   -- will include all valid indices
   local child_keys = {}

   -- check the list
   local list_key = obj_id.."::list"
   if redis.call("exists", list_key) == 1 then
      local num_children = redis.call("llen", list_key)
      if num_children > 0 then
	 -- Each index is a valid key.
	 for i=1,num_children do
	    table.insert(child_keys, tostring(i-1))
	 end
      end
   end

   -- then, check hash keys
   local obj_keys = redis.call('hkeys', obj_id)
   for i=1,txwtf.core.tablelength(obj_keys) do
      local obj_key = obj_keys[i]
      if txwtf.core.startswith(obj_key, txwtf.child_prefix) then
	 table.insert(
	    child_keys,
	    string.sub(
	       obj_key, string.len(txwtf.child_prefix)+1, -1))
      end
   end

   return child_keys
end

function txwtf.core.getobj(obj_id, depth)
   -- get object keys and values
   local raw_obj_keys = redis.call('hkeys', obj_id)
   -- Copy to mutable tables since redis.call returns readonly tables
   local obj_keys = {}
   for i = 1, #raw_obj_keys do
      obj_keys[i] = raw_obj_keys[i]
   end
   
   local vals = {}
   if txwtf.core.tablelength(obj_keys) > 0 then
      local raw_vals = redis.call('hmget', obj_id, unpack(obj_keys))
      for i = 1, #raw_vals do
         vals[i] = raw_vals[i]
      end
   else
      return nil
   end
   local obj = txwtf.core.zip(obj_keys, vals)

   -- get children objects
   local new_depth = depth - 1
   local children = {}

   -- First, check the object list if any.  Only recurse into list
   -- children while depth remains, exactly like the hash-key branch below
   -- (`if new_depth > 0`).  Without this guard a depth-1 getobj walked the
   -- node's entire list subtree -- O(list size) per call -- which on a big
   -- node (e.g. a channel's message list) exceeds the server's Lua time
   -- limit and wedges it with BUSY.  No depth-1 caller uses these
   -- children; get_all_values does its own list recursion.
   local list_key = obj_id.."::list"
   if new_depth > 0 and redis.call("exists", list_key) == 1 then
     local num_children = redis.call("llen", list_key)
     if num_children > 0 then
       local elements = redis.call("lrange", list_key, 0, -1)
       -- Each element is an object key. Pull values from each and
       -- add to retvals. TODO: support literal values
       for i=1,num_children do
         local child = txwtf.core.getobj(elements[i], new_depth)
	 table.insert(children, child)
       end
     end
   end

   -- then, check hash keys
   local prefix = txwtf.child_prefix
   for i=1,txwtf.core.tablelength(obj_keys) do
      local obj_key = obj_keys[i]
      if txwtf.core.startswith(obj_key, prefix) then
	 if new_depth > 0 then
	    local child = txwtf.core.getobj(vals[i], new_depth)
	    table.insert(children, child)
	 end
      end
   end

   -- make sure self id is set
   if not txwtf.core.has_key(obj_keys, "id") then
      table.insert(obj_keys, "id")
      table.insert(vals, obj_id)
      redis.call('hset', obj_id, "id", obj_id)
   end

   return {obj_keys, vals, children}
end
