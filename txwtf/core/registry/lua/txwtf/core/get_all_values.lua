function txwtf.core.get_all_values(obj_id, depth, start, stop, real_idx)
   -- Given the specified object, return all keys and subkeys
   -- with their values in a single collapsed dict list.
   -- If this object has a list, use start and stop when
   -- calling lrange below. Default values for start and stop are
   -- 0 and -1 to represent the full range. real_idx is used for
   -- list elements to override their own name given that an lrange
   -- call can return sub ranges of elements, thus causing the elements
   -- to report a wrong name for themselves in that context.

   local len = txwtf.core.tablelength
   local has_key = txwtf.core.has_key
   local object_key = txwtf.core.object_key
   local startswith = txwtf.core.startswith
   local zip = txwtf.core.zip
   local retvals = {}

   depth = tonumber(depth)
   
   if depth <= 0 then
      return retvals
   end

   local obj_data = txwtf.core.getobj(obj_id, 1)
   if obj_data == nil then
      return retvals
   end

   -- grab the object and bail if we can't
   local obj_keys = obj_data[1]
   local obj = zip(obj_data[1], obj_data[2])
   local obj_key_path = object_key(obj_id)
   local obj_vals = {}
   if len(obj_keys) > 0 then
      obj_vals = redis.call('hmget', obj_id, unpack(obj_keys))
   else
      return retvals
   end

   -- substitute a real index for this value which happens when
   -- we are grabbing a sub list using lrange
   local real_idx = real_idx or nil
   if real_idx ~= nil then
      obj_key_path[len(obj_key_path)] = tostring(real_idx)
   end

   -- If this object has children, add each to retvals.
   local new_depth = depth - 1
   local num_children = 0
   local child_retvals = {}

   -- First, check the object list if any
   local list_key = obj_id.."::list"
   if redis.call("exists", list_key) == 1 then
      num_children = redis.call("llen", list_key)
      if num_children > 0 then
	 local start = start or 0
	 local stop = stop or -1
	 local elements = redis.call("lrange", list_key, start, stop)
	 -- Each element is an object key. Pull values from each and
	 -- add to retvals.
	 -- TODO: support literal values
	 -- TODO: support multidimensional start/stop
	 for i=1,len(elements) do
	    child_retvals = txwtf.core.get_all_values(
	       elements[i], new_depth, 0, -1, i-1)
	    for j=1,len(child_retvals) do
	       table.insert(retvals, child_retvals[j])
	    end
	 end
      end
   end

   -- Next, check hash keys
   local prefix = txwtf.child_prefix
   for i=1,len(obj_keys) do
      local obj_key = obj_keys[i]
      if startswith(obj_key, prefix) then
	 num_children = num_children + 1
	 child_retvals = txwtf.core.get_all_values(
	    obj_vals[i], new_depth)
	 for i=1,len(child_retvals) do
	    table.insert(retvals, child_retvals[i])
	 end
      end
   end

   -- if this object doesn't have children and has a value key,
   -- add it to retvals
   if num_children == 0 then
      if has_key(obj, "value") then
         -- start with the length which is the length of the
         -- object keypath plus 1 for the value of the object.
         table.insert(retvals, len(obj_key_path)+1)

         -- then insert the full object key path
         for i=1,len(obj_key_path) do
            table.insert(retvals, obj_key_path[i])
         end

         -- finally, add the value
         table.insert(retvals, obj["value"])
      end
   end

   return retvals
end
