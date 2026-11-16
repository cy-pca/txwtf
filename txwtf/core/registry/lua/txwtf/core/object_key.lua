function txwtf.core.object_key(obj_id)
   -- return all the sub keys in the hierarchy to address
   -- this object.
   local keys = {}

   repeat
      local obj_data = txwtf.core.getobj(obj_id, 1)
      if obj_data == nil then
	 -- return nil
	 return {}
      end
      local obj = txwtf.core.zip(obj_data[1], obj_data[2])
      table.insert(keys, obj.name)
      if txwtf.core.has_key(obj, "parent_id") then
	 obj_id = obj.parent_id
      else
	 obj_id = nil
      end
   until(obj_id == nil)

   local rev_keys = {}
   for i = txwtf.core.tablelength(keys), 1, -1 do
      table.insert(rev_keys, keys[i])
   end

   return rev_keys
end
