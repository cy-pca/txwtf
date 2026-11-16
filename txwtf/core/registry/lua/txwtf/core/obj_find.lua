function txwtf.core.obj_find(obj_id, pattern, depth)
   -- This works like the unix find command. Starting at the
   -- specified key_list, returns the list of objects who's names
   -- match the pattern. Depth is the max depth into the hierarchy
   -- this search will go.
   -- TODO: finish this
   local retvals = {}

   if depth <= 0 then
      return retvals
   end

   local obj_data = txwtf.core.getobj(obj_id, 1)
   if obj_data == nil then
      return retvals
   end

   -- check if the name of this object
   -- matches the pattern.
   local obj_keys = obj_data[1]
   local obj_vals = obj_data[2]
   local obj = txwtf.core.zip(obj_data[1], obj_data[2])
   local obj_name = obj["name"]
   if obj_name ~= nil then
      local result = string.find(obj_name, pattern)
      if result ~= nil then
         table.insert(retvals, txwtf.core.object_key(obj_id))
      end
   end

   -- check any children
   local prefix = txwtf.child_prefix
   local new_depth = depth - 1
   for i=1,txwtf.core.tablelength(obj_keys) do
      local obj_key = obj_keys[i]
      if txwtf.core.startswith(obj_key, prefix) then
	 local child_retvals = txwtf.core.obj_find(
	    obj_vals[i], pattern, new_depth)
	 for i=1,txwtf.core.tablelength(child_retvals) do
	    table.insert(retvals, child_retvals[i])
	 end
      end
   end

   return retvals
end
